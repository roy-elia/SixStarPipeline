"""A weekly review of how published Shorts and Telegram rejects performed.

The review reads evidence this pipeline already holds, asks Claude to diagnose
it, and records at most three proposed changes for the operator to approve,
reject or defer. It proposes and never applies: nothing here edits a setting, a
route, a playbook or code. "Improving" means approved proposals are tracked
until their outcome is recorded, and later reviews see how earlier proposals
fared as bounded counts.

Two modes follow one flag. While
``YOUTUBE_DERIVED_METRICS_COMPLIANCE_ACCEPTED`` is false the evidence carries
raw counts and first-party facts only, no video is rated, and no proposal may
rest on a derived measure. After Google's written acceptance the evidence adds
retention and subscribers, verdicts are allowed once the sample floor is met,
and every derived statement is labelled.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from config import Settings, get_settings
from services.checkpoint_security import (
    dedicated_storage_path,
    ensure_dedicated_storage_directory,
    migrate_legacy_sqlite,
    secure_private_file,
)
from services.digest_analysis import MIN_OWNED_POSTS_FOR_CONFIDENCE
from services.reviewer_feedback import FeedbackStore, sanitize_feedback_text
from services.youtube_performance import (
    YouTubePerformanceSnapshot,
    YouTubePerformanceStore,
)


logger = logging.getLogger(__name__)

DERIVED_LABEL = "Independently calculated; not supplied by YouTube"
MAX_PROPOSALS = 3
#: Raw statistics may be kept for 30 days; accepted derived observations for 36
#: months (docs/youtube-compliance-audit.md).
RAW_RETENTION_DAYS = 30
DERIVED_RETENTION_DAYS = 36 * 30
MAX_TEXT = 60
_ACCOUNT_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")

ReviewMode = Literal["raw_only", "derived"]
Verdict = Literal["strong", "typical", "weak", "unrated"]
CauseCode = Literal[
    "weak_hook",
    "source_quality",
    "duration",
    "title",
    "posting_time",
    "review_rejections",
    "supply_shortfall",
    "insufficient_data",
]
ProposalKind = Literal[
    "metadata_playbook",
    "clip_selection",
    "source_weighting",
    "posting_window",
    "register_experiment",
]
ProposalStatus = Literal["pending", "approved", "rejected", "deferred"]
ProposalOutcome = Literal["helped", "no_effect", "inconclusive", "harmed"]

#: Without derived metrics nothing may be proposed from a YouTube-derived
#: comparison, so only changes the pipeline's own facts can support remain.
RAW_ONLY_PROPOSAL_KINDS = frozenset(
    {"clip_selection", "source_weighting", "register_experiment"}
)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Cause(_Model):
    code: CauseCode
    evidence_keys: list[str] = Field(..., min_length=1, max_length=4)
    confidence: Literal["low", "medium", "high"]


class VideoDiagnosis(_Model):
    video_id: str = Field(..., max_length=64)
    verdict: Verdict
    causes: list[Cause] = Field(default_factory=list, max_length=3)


class Proposal(_Model):
    kind: ProposalKind
    change: str = Field(..., min_length=10, max_length=240)
    expected_effect: str = Field(..., min_length=10, max_length=200)
    measure: str = Field(..., min_length=10, max_length=200)
    evidence_keys: list[str] = Field(..., min_length=1, max_length=5)
    minimum_posts: int = Field(..., ge=2, le=100)


class ReviewResult(_Model):
    summary: str = Field(..., min_length=10, max_length=400)
    videos: list[VideoDiagnosis] = Field(default_factory=list, max_length=12)
    proposals: list[Proposal] = Field(default_factory=list, max_length=MAX_PROPOSALS)


@dataclass(frozen=True, slots=True)
class ReviewEvidence:
    """Everything the model may cite, as a flat map of named facts."""

    mode: ReviewMode
    facts: Mapping[str, str | int | float]
    video_ids: tuple[str, ...]

    def digest(self) -> str:
        payload = json.dumps(
            {"mode": self.mode, "facts": dict(self.facts)},
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


SYSTEM_PROMPT = """\
You review how a GTA 6 gameplay Shorts channel's recent posts and reviewer
decisions turned out, and say what the evidence does and does not support.

You receive a JSON object of named facts. Every claim you make must cite the
fact names that support it in evidence_keys, and may cite only names that
appear in the input. Do not state any number, name or event that is not in the
facts. If the sample is small or the facts do not point to a cause, say so with
the cause code insufficient_data rather than guessing.

mode "raw_only": video counts are raw and no video may be rated, so every
verdict must be "unrated". Propose only clip_selection, source_weighting or
register_experiment changes, and only from first-party facts (reviewer reject
reasons, source accounts, durations, publishing counts).
mode "derived": rate a video strong, typical or weak only when
sample.owned_posts is at least sample.floor; otherwise use "unrated".

Propose at most three changes, fewest and best supported first. Each needs the
change, the expected effect, how it will be measured, and the number of posts
needed before the result means anything. History facts (history.*) count past
proposals by kind and outcome: prefer kinds that helped, and do not repeat a
kind that was rejected or had no effect unless the new evidence is different.
The channel's title rule (4-5 words, says GTA 6, one trailing emoji, no
question) is set by the operator; you may not propose overriding it without
evidence from this input.

Fixed pipeline rules. Never propose changing them; a proposal that depends on
breaking one is discarded:
- Renders are 1080x1920 and 30-45 seconds long. Shorter clips exist only as a
  documented rescue for complete native sources, so do not propose clip length
  outside 30-45 seconds. Footage is never padded, zoomed or replayed.
- A human approves every post; the posting window, daily cadence and queue
  depth are scheduler limits, and only the operator changes them.
- Rights, watermark and platform-policy gates are not tunable. Sources are
  only the creators who granted permission, and the channel shows gameplay
  only: never propose cutscenes, story missions, spoilers, leaks or mods.

When sample.mature_posts is below sample.floor, a view-count difference between
a few posts is not evidence. In that case propose only register_experiment, or
a change that cites a rejects.* fact; otherwise propose nothing and say the
sample is too small.
All text you write is for the channel owner to read. Write plain sentences."""


def _clean(value: object, *, limit: int = MAX_TEXT) -> str:
    return sanitize_feedback_text(str(value), max_length=limit).replace("\n", " ")


def _account(value: str | None) -> str:
    handle = (value or "").casefold().lstrip("@")
    return handle if _ACCOUNT_PATTERN.fullmatch(handle) else "unknown"


def _latest_per_video(
    snapshots: list[YouTubePerformanceSnapshot],
) -> dict[str, dict[int, YouTubePerformanceSnapshot]]:
    grouped: dict[str, dict[int, YouTubePerformanceSnapshot]] = {}
    for snapshot in snapshots:
        grouped.setdefault(snapshot.video_id, {})[snapshot.window_hours] = snapshot
    return grouped


def build_evidence(
    settings: Settings | None = None,
    *,
    now: datetime | None = None,
    performance_store: YouTubePerformanceStore | None = None,
    feedback_store: FeedbackStore | None = None,
    review_store: "PerformanceReviewStore | None" = None,
) -> ReviewEvidence:
    """Assemble the citeable facts deterministically, with no network or model."""

    settings = settings or get_settings()
    instant = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    derived = bool(settings.youtube_derived_metrics_compliance_accepted)
    since = instant - timedelta(days=settings.performance_review_lookback_days)
    performance = performance_store or YouTubePerformanceStore(settings=settings)
    feedback = feedback_store or FeedbackStore.from_settings(settings)

    facts: dict[str, str | int | float] = {
        "mode": "derived" if derived else "raw_only",
        "sample.floor": MIN_OWNED_POSTS_FOR_CONFIDENCE,
    }
    grouped = _latest_per_video(
        [
            snapshot
            for snapshot in performance.snapshots()
            if snapshot.published_at >= since
        ]
    )
    ordered = sorted(
        grouped.items(),
        key=lambda item: max(row.published_at for row in item[1].values()),
        reverse=True,
    )
    mature = 0
    video_ids: list[str] = []
    for video_id, windows in ordered[: settings.performance_review_max_videos]:
        video_ids.append(video_id)
        latest = windows.get(72) or windows[max(windows)]
        if 72 in windows:
            mature += 1
        prefix = f"video.{video_id}"
        facts[f"{prefix}.title"] = _clean(latest.metadata_title or "untitled")
        facts[f"{prefix}.account"] = _account(latest.origin_account)
        facts[f"{prefix}.age_days"] = int(
            (instant - latest.published_at).total_seconds() // 86_400
        )
        if latest.hook_text:
            facts[f"{prefix}.hook"] = _clean(latest.hook_text, limit=120)
        if latest.duration_seconds is not None:
            facts[f"{prefix}.duration_s"] = round(latest.duration_seconds, 1)
        for hours, row in sorted(windows.items()):
            facts[f"{prefix}.views_{hours}h"] = row.views
        facts[f"{prefix}.likes_72h"] = latest.likes
        facts[f"{prefix}.comments_72h"] = latest.comments
        if derived:
            if latest.average_view_percentage is not None:
                facts[f"{prefix}.retention_pct"] = round(
                    latest.average_view_percentage, 1
                )
            if latest.subscribers_gained is not None:
                facts[f"{prefix}.subscribers_gained"] = latest.subscribers_gained
    facts["sample.owned_posts"] = len(ordered)
    facts["sample.mature_posts"] = mature

    outcomes = feedback.outcomes_since(since)
    facts["reviews.approved"] = outcomes.approved
    facts["reviews.rejected"] = outcomes.rejected
    for reason, count in outcomes.reasons.most_common(6):
        facts[f"rejects.reason.{reason.value}"] = count
    for account, count in outcomes.rejected_by_account.most_common(5):
        if _ACCOUNT_PATTERN.fullmatch(account):
            facts[f"rejects.account.{account}"] = count

    store = review_store or PerformanceReviewStore(settings=settings)
    for (kind, status, outcome), count in sorted(store.history().items()):
        facts[f"history.{kind}.{status}.{outcome or 'none'}"] = count
    return ReviewEvidence(
        mode="derived" if derived else "raw_only",
        facts=facts,
        video_ids=tuple(video_ids),
    )


def has_reviewable_evidence(evidence: ReviewEvidence) -> bool:
    """Whether there is anything to review: a measured post or a reviewed clip."""

    facts = evidence.facts
    return bool(
        evidence.video_ids
        or facts.get("reviews.approved")
        or facts.get("reviews.rejected")
    )


def validate_result(result: ReviewResult, evidence: ReviewEvidence) -> list[str]:
    """Deterministic checks the model cannot talk its way past; empty means ok."""

    problems: list[str] = []
    known = set(evidence.facts)
    floor_met = int(evidence.facts.get("sample.owned_posts", 0)) >= int(
        evidence.facts["sample.floor"]
    )
    seen: set[str] = set()
    for diagnosis in result.videos:
        if diagnosis.video_id not in evidence.video_ids:
            problems.append(f"unknown video {diagnosis.video_id}")
        if diagnosis.video_id in seen:
            problems.append(f"duplicate video {diagnosis.video_id}")
        seen.add(diagnosis.video_id)
        if diagnosis.verdict != "unrated" and not (
            evidence.mode == "derived" and floor_met
        ):
            problems.append(f"{diagnosis.video_id} rated without derived data/sample")
        for cause in diagnosis.causes:
            problems.extend(_unknown_keys(cause.evidence_keys, known))
    thin_sample = int(evidence.facts.get("sample.mature_posts", 0)) < int(
        evidence.facts["sample.floor"]
    )
    for proposal in result.proposals:
        problems.extend(_unknown_keys(proposal.evidence_keys, known))
        if (
            thin_sample
            and proposal.kind != "register_experiment"
            and not any(key.startswith("rejects.") for key in proposal.evidence_keys)
        ):
            problems.append(f"{proposal.kind} rests on a sample below the floor")
        if _length_outside_render_window(proposal):
            problems.append("proposes a clip length outside the 30-45 s render window")
        if evidence.mode == "raw_only" and proposal.kind not in RAW_ONLY_PROPOSAL_KINDS:
            problems.append(f"{proposal.kind} needs derived metrics")
        if proposal.kind == "source_weighting" and not any(
            key.startswith(("rejects.", "reviews.", "video.")) for key in proposal.evidence_keys
        ):
            problems.append("source_weighting cites no source evidence")
    return problems


_SECONDS_PATTERN = re.compile(
    r"(\d+(?:\.\d+)?)(?:\s*(?:-|to)\s*(\d+(?:\.\d+)?))?\s*(?:s|secs?|seconds?)\b",
    re.IGNORECASE,
)
_LENGTH_CONTEXT = re.compile(r"\b(?:length|duration|runtime)\b|\bclips? of\b", re.IGNORECASE)
RENDER_WINDOW_SECONDS = (30.0, 45.0)


def _length_outside_render_window(proposal: Proposal) -> bool:
    """Whether a proposal about clip length names a duration the renderer refuses.

    Only proposals that talk about length are checked, so a hook that is "the
    first 3 seconds" is not mistaken for a clip duration.
    """

    text = f"{proposal.change} {proposal.expected_effect}"
    if not _LENGTH_CONTEXT.search(text):
        return False
    low, high = RENDER_WINDOW_SECONDS
    for match in _SECONDS_PATTERN.finditer(text):
        values = [float(group) for group in match.groups() if group is not None]
        if any(value < low or value > high for value in values):
            return True
    return False


def _unknown_keys(keys: list[str], known: set[str]) -> list[str]:
    return [f"unknown evidence key {key!r}" for key in keys if key not in known]


@dataclass(frozen=True, slots=True)
class ReviewRun:
    status: Literal["stored", "unchanged", "nothing_to_review", "invalid", "disabled"]
    review_id: int | None = None
    cost_usd: float = 0.0
    problems: tuple[str, ...] = ()


async def run_review(
    settings: Settings | None = None,
    *,
    now: datetime | None = None,
    performance_store: YouTubePerformanceStore | None = None,
    feedback_store: FeedbackStore | None = None,
    review_store: "PerformanceReviewStore | None" = None,
    caller: Any = None,
) -> ReviewRun:
    """Build the evidence, ask Claude once, validate, and store the result.

    Fails closed: a disabled flag, unchanged evidence, an unreadable key, a
    spend block, a timeout or a result that cites facts it was not given all
    end without a stored review. ``caller`` replaces the Claude request in tests.
    """

    settings = settings or get_settings()
    if not settings.performance_review_enabled:
        return ReviewRun("disabled")
    instant = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    store = review_store or PerformanceReviewStore(settings=settings)
    evidence = build_evidence(
        settings,
        now=instant,
        performance_store=performance_store,
        feedback_store=feedback_store,
        review_store=store,
    )
    if not has_reviewable_evidence(evidence):
        return ReviewRun("nothing_to_review")
    # The model is paid per request, so a week with identical evidence is not
    # reviewed twice.
    if store.has_evidence(evidence.digest()):
        return ReviewRun("unchanged")

    if caller is None:
        from services.anthropic_llm import call_claude_structured as caller

    response = await asyncio.wait_for(
        caller(
            settings=settings,
            model=settings.anthropic_text_model,
            effort=settings.performance_review_effort,
            max_tokens=settings.anthropic_text_max_tokens,
            system=SYSTEM_PROMPT,
            user_content=[
                {
                    "type": "text",
                    "text": json.dumps(
                        {"mode": evidence.mode, "facts": dict(evidence.facts)},
                        sort_keys=True,
                    ),
                }
            ],
            schema=ReviewResult,
            purpose="performance_review",
            cache_system=True,
        ),
        timeout=settings.performance_review_timeout_seconds,
    )
    cost = float(response.cost_usd)
    try:
        result = ReviewResult.model_validate(response.parsed)
    except ValidationError as exc:
        return ReviewRun("invalid", cost_usd=cost, problems=(f"schema: {len(exc.errors())} error(s)",))
    problems = validate_result(result, evidence)
    if problems:
        return ReviewRun("invalid", cost_usd=cost, problems=tuple(problems[:8]))
    review_id = store.add_review(
        evidence=evidence,
        result=result,
        model=settings.anthropic_text_model,
        cost_usd=cost,
        created_at=instant,
    )
    return ReviewRun("stored", review_id=review_id, cost_usd=cost)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('raw_only', 'derived')),
    evidence_sha256 TEXT NOT NULL UNIQUE,
    evidence_json TEXT NOT NULL,
    result_json TEXT NOT NULL,
    model TEXT NOT NULL,
    cost_usd REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    review_id INTEGER NOT NULL REFERENCES reviews(id),
    kind TEXT NOT NULL,
    change TEXT NOT NULL,
    expected_effect TEXT NOT NULL,
    measure TEXT NOT NULL,
    evidence_keys_json TEXT NOT NULL,
    minimum_posts INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'approved', 'rejected', 'deferred')),
    decided_at TEXT,
    outcome TEXT CHECK (outcome IN ('helped', 'no_effect', 'inconclusive', 'harmed')),
    outcome_note TEXT,
    outcome_at TEXT
);
CREATE INDEX IF NOT EXISTS proposals_review_idx ON proposals (review_id);
CREATE TABLE IF NOT EXISTS history (
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    outcome TEXT NOT NULL DEFAULT '',
    n INTEGER NOT NULL,
    PRIMARY KEY (kind, status, outcome)
);
"""


@dataclass(frozen=True, slots=True)
class StoredProposal:
    id: int
    review_id: int
    kind: str
    change: str
    expected_effect: str
    measure: str
    minimum_posts: int
    status: ProposalStatus
    outcome: str | None


@dataclass(frozen=True, slots=True)
class StoredReview:
    id: int
    created_at: datetime
    mode: ReviewMode
    result: ReviewResult
    proposals: tuple[StoredProposal, ...]


class PerformanceReviewStore:
    """Private SQLite record of reviews, proposals, decisions and outcomes."""

    def __init__(self, settings: Settings | None = None, *, path: Path | None = None) -> None:
        self.settings = settings or get_settings()
        requested = (path or self.settings.performance_review_ledger_path).expanduser()
        self.requested_path = requested
        self.path = dedicated_storage_path(requested, "ledgers")
        ensure_dedicated_storage_directory(requested.parent, "ledgers")
        migrate_legacy_sqlite(requested, self.path, category="ledgers")
        secure_private_file(self.path, category="ledgers")
        with self._connection() as connection:
            connection.executescript(_SCHEMA)

    def has_evidence(self, digest: str) -> bool:
        with self._connection() as connection:
            return (
                connection.execute(
                    "SELECT 1 FROM reviews WHERE evidence_sha256 = ?", (digest,)
                ).fetchone()
                is not None
            )

    def add_review(
        self,
        *,
        evidence: ReviewEvidence,
        result: ReviewResult,
        model: str,
        cost_usd: float,
        created_at: datetime,
    ) -> int:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                cursor = connection.execute(
                    """
                    INSERT INTO reviews (
                        created_at, mode, evidence_sha256, evidence_json,
                        result_json, model, cost_usd
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        created_at.astimezone(timezone.utc).isoformat(),
                        evidence.mode,
                        evidence.digest(),
                        json.dumps(dict(evidence.facts), sort_keys=True),
                        result.model_dump_json(),
                        model,
                        cost_usd,
                    ),
                )
                review_id = int(cursor.lastrowid)
                for proposal in result.proposals[:MAX_PROPOSALS]:
                    connection.execute(
                        """
                        INSERT INTO proposals (
                            review_id, kind, change, expected_effect, measure,
                            evidence_keys_json, minimum_posts
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            review_id,
                            proposal.kind,
                            _clean(proposal.change, limit=240),
                            _clean(proposal.expected_effect, limit=200),
                            _clean(proposal.measure, limit=200),
                            json.dumps(proposal.evidence_keys),
                            proposal.minimum_posts,
                        ),
                    )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return review_id

    def decide(
        self,
        proposal_id: int,
        status: Literal["approved", "rejected", "deferred"],
        *,
        now: datetime | None = None,
    ) -> bool:
        """Record the operator's decision once; a decided proposal is final.

        A deferred proposal may still be approved or rejected later.
        """

        stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
        with self._connection() as connection:
            cursor = connection.execute(
                """
                UPDATE proposals SET status = ?, decided_at = ?
                WHERE id = ? AND status IN ('pending', 'deferred')
                """,
                (status, stamp, proposal_id),
            )
        return cursor.rowcount == 1

    def record_outcome(
        self,
        proposal_id: int,
        outcome: ProposalOutcome,
        note: str | None = None,
        *,
        now: datetime | None = None,
    ) -> bool:
        """Attach a measured outcome to an approved proposal, once."""

        stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
        with self._connection() as connection:
            cursor = connection.execute(
                """
                UPDATE proposals SET outcome = ?, outcome_note = ?, outcome_at = ?
                WHERE id = ? AND status = 'approved' AND outcome IS NULL
                """,
                (outcome, _clean(note, limit=240) if note else None, stamp, proposal_id),
            )
        return cursor.rowcount == 1

    def history(self) -> dict[tuple[str, str, str], int]:
        """Counts of decided proposals by kind, status and outcome."""

        totals: dict[tuple[str, str, str], int] = {}
        with self._connection() as connection:
            for row in connection.execute(
                "SELECT kind, status, outcome, n FROM history"
            ).fetchall():
                totals[(row["kind"], row["status"], row["outcome"])] = int(row["n"])
            for row in connection.execute(
                """
                SELECT kind, status, COALESCE(outcome, '') AS outcome, COUNT(*) AS n
                FROM proposals WHERE status != 'pending'
                GROUP BY kind, status, COALESCE(outcome, '')
                """
            ).fetchall():
                key = (row["kind"], row["status"], row["outcome"])
                totals[key] = totals.get(key, 0) + int(row["n"])
        return totals

    def latest(self, *, derived_allowed: bool) -> StoredReview | None:
        """The newest review the current compliance setting allows to be shown."""

        query = "SELECT * FROM reviews"
        if not derived_allowed:
            query += " WHERE mode = 'raw_only'"
        query += " ORDER BY created_at DESC, id DESC LIMIT 1"
        with self._connection() as connection:
            row = connection.execute(query).fetchone()
            if row is None:
                return None
            proposals = connection.execute(
                "SELECT * FROM proposals WHERE review_id = ? ORDER BY id",
                (row["id"],),
            ).fetchall()
        return StoredReview(
            id=int(row["id"]),
            created_at=datetime.fromisoformat(row["created_at"]),
            mode=row["mode"],
            result=ReviewResult.model_validate_json(row["result_json"]),
            proposals=tuple(
                StoredProposal(
                    id=int(item["id"]),
                    review_id=int(item["review_id"]),
                    kind=item["kind"],
                    change=item["change"],
                    expected_effect=item["expected_effect"],
                    measure=item["measure"],
                    minimum_posts=int(item["minimum_posts"]),
                    status=item["status"],
                    outcome=item["outcome"],
                )
                for item in proposals
            ),
        )

    def prune(self, *, now: datetime | None = None) -> int:
        """Delete reviews past their retention, keeping decision counts.

        Raw-mode reviews hold raw YouTube statistics and go after 30 days;
        derived-mode reviews after 36 months. Decided proposals are folded into
        ``history`` first so a later review still sees how past advice fared.
        """

        instant = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        removed = 0
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                for mode, days in (
                    ("raw_only", RAW_RETENTION_DAYS),
                    ("derived", DERIVED_RETENTION_DAYS),
                ):
                    cutoff = (instant - timedelta(days=days)).isoformat()
                    ids = [
                        int(row["id"])
                        for row in connection.execute(
                            "SELECT id FROM reviews WHERE mode = ? AND created_at < ?",
                            (mode, cutoff),
                        ).fetchall()
                    ]
                    for review_id in ids:
                        connection.execute(
                            """
                            INSERT INTO history (kind, status, outcome, n)
                            SELECT kind, status, COALESCE(outcome, ''), COUNT(*)
                            FROM proposals
                            WHERE review_id = ? AND status != 'pending'
                            GROUP BY kind, status, COALESCE(outcome, '')
                            ON CONFLICT(kind, status, outcome)
                            DO UPDATE SET n = n + excluded.n
                            """,
                            (review_id,),
                        )
                        connection.execute(
                            "DELETE FROM proposals WHERE review_id = ?", (review_id,)
                        )
                        connection.execute("DELETE FROM reviews WHERE id = ?", (review_id,))
                        removed += 1
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return removed

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        self._tighten_permissions()
        connection = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 30000")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = FULL")
        try:
            yield connection
        finally:
            connection.close()
            self._tighten_permissions()

    def _tighten_permissions(self) -> None:
        secure_private_file(self.path, category="ledgers")
        for suffix in ("-wal", "-shm"):
            secure_private_file(Path(f"{self.path}{suffix}"), category="ledgers")


def render_review_lines(review: StoredReview) -> tuple[str, ...]:
    """Plain lines for the digest; derived-mode text carries its label."""

    lines = [review.result.summary]
    if review.mode == "derived":
        lines.append(DERIVED_LABEL.lower())
    for proposal in review.proposals:
        mark = proposal.status
        if proposal.outcome:
            mark += f", {proposal.outcome.replace('_', ' ')}"
        lines.append(
            f"#{proposal.id} [{proposal.kind}] {proposal.change} ({mark}; "
            f"measure over {proposal.minimum_posts}+ posts)"
        )
    if any(item.status == "pending" for item in review.proposals):
        lines.append(
            "decide with: performance_review_worker.py decide <id> approve|reject|defer"
        )
    return tuple(lines)
