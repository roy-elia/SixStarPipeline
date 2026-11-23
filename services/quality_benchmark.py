"""Private local storage and aggregate reporting for reviewed source quality."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import stat
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Iterator, Mapping, Sequence
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4


DEFAULT_MAX_EXAMPLES = 1_000
DEFAULT_RETENTION_DAYS = 365
MAX_TEXT_LENGTH = 500
SCHEMA_VERSION = 1

_PLATFORM_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{0,49}$")
_BEARER_PATTERN = re.compile(r"(?i)\bBearer\s+[^\s,;]+")
_TELEGRAM_TOKEN_PATTERN = re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{20,}\b")
_KNOWN_TOKEN_PATTERN = re.compile(
    r"\b(?:sk-(?:ant-|proj-)?|ghp_|github_pat_|xox[baprs]-|AIza)"
    r"[A-Za-z0-9_-]{8,}\b"
)
_SECRET_ASSIGNMENT_PATTERN = re.compile(
    r"(?i)\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|password|secret)"
    r"\s*[:=]\s*[^\s,;]+"
)


class ReviewDecision(str, Enum):
    """Human disposition for a source example."""

    APPROVED = "approved"
    REJECTED = "rejected"


class QualityComponent(str, Enum):
    """Stable quality dimensions used for calibration."""

    TECHNICAL = "technical"
    VISUAL = "visual"
    ACTION = "action"
    VERTICAL_FIT = "vertical_fit"
    AUDIO = "audio"
    NARRATIVE = "narrative"
    ORIGINALITY = "originality"
    VIRAL_POTENTIAL = "viral_potential"
    OVERALL = "overall"


class RejectionCode(str, Enum):
    """Machine-readable categories for rejected examples."""

    LOW_TECHNICAL_QUALITY = "low_technical_quality"
    LOW_ACTION = "low_action"
    POOR_VERTICAL_FIT = "poor_vertical_fit"
    POOR_AUDIO = "poor_audio"
    WEAK_NARRATIVE = "weak_narrative"
    WATERMARKED = "watermarked"
    PREEDITED = "preedited"
    DUPLICATE = "duplicate"
    FACTUAL_CONCERN = "factual_concern"
    UNSAFE_OR_INELIGIBLE = "unsafe_or_ineligible"
    OTHER = "other"


@dataclass(frozen=True, slots=True)
class SourceExample:
    """Small, media-free description of a reviewed source."""

    platform: str
    source_id: str | None = None
    source_url: str | None = None
    origin_account: str | None = None
    published_at: datetime | None = None
    duration_seconds: float | None = None
    view_count: int | None = None

    def __post_init__(self) -> None:
        platform = self.platform.strip().casefold()
        if not _PLATFORM_PATTERN.fullmatch(platform):
            raise ValueError("platform must be a short lowercase identifier")
        object.__setattr__(self, "platform", platform)

        source_id = _optional_bounded(self.source_id, "source_id", 300)
        source_url = _optional_bounded(self.source_url, "source_url", 2_000)
        account = _optional_bounded(self.origin_account, "origin_account", 200)
        if source_id is None and source_url is None:
            raise ValueError("source_id or source_url is required")
        object.__setattr__(self, "source_id", source_id)
        object.__setattr__(self, "source_url", source_url)
        object.__setattr__(self, "origin_account", account)

        if self.published_at is not None and self.published_at.tzinfo is None:
            raise ValueError("published_at must include a timezone")
        if self.duration_seconds is not None:
            if not math.isfinite(self.duration_seconds) or self.duration_seconds <= 0:
                raise ValueError("duration_seconds must be a positive finite number")
        if self.view_count is not None and self.view_count < 0:
            raise ValueError("view_count must not be negative")


@dataclass(frozen=True, slots=True)
class ComponentScore:
    """A normalized zero-to-one-hundred score for one component."""

    component: QualityComponent
    score: float

    def __post_init__(self) -> None:
        component = QualityComponent(self.component)
        score = float(self.score)
        if not math.isfinite(score) or not 0 <= score <= 100:
            raise ValueError("component scores must be finite and between 0 and 100")
        object.__setattr__(self, "component", component)
        object.__setattr__(self, "score", score)


@dataclass(frozen=True, slots=True)
class RejectionReason:
    """Structured reason associated with a rejected review."""

    code: RejectionCode
    component: QualityComponent | None = None
    detail: str | None = None

    def __post_init__(self) -> None:
        code = RejectionCode(self.code)
        component = (
            QualityComponent(self.component) if self.component is not None else None
        )
        detail = _optional_bounded(self.detail, "rejection detail", MAX_TEXT_LENGTH)
        if code is RejectionCode.OTHER and detail is None:
            raise ValueError("the 'other' rejection code requires detail")
        object.__setattr__(self, "code", code)
        object.__setattr__(self, "component", component)
        object.__setattr__(self, "detail", detail)


@dataclass(frozen=True, slots=True)
class QualityReview:
    """Typed input accepted by :class:`QualityBenchmarkStore`."""

    source: SourceExample
    decision: ReviewDecision
    scores: tuple[ComponentScore, ...]
    rejection_reasons: tuple[RejectionReason, ...] = ()
    reviewed_at: datetime | None = None

    def __post_init__(self) -> None:
        decision = ReviewDecision(self.decision)
        scores = tuple(self.scores)
        reasons = tuple(self.rejection_reasons)
        if not scores:
            raise ValueError("at least one component score is required")
        components = [score.component for score in scores]
        if len(components) != len(set(components)):
            raise ValueError("each quality component may be scored only once")
        if decision is ReviewDecision.REJECTED and not reasons:
            raise ValueError("rejected reviews require at least one rejection reason")
        if decision is ReviewDecision.APPROVED and reasons:
            raise ValueError("approved reviews cannot include rejection reasons")
        if self.reviewed_at is not None and self.reviewed_at.tzinfo is None:
            raise ValueError("reviewed_at must include a timezone")
        object.__setattr__(self, "decision", decision)
        object.__setattr__(self, "scores", scores)
        object.__setattr__(self, "rejection_reasons", reasons)


@dataclass(frozen=True, slots=True)
class ReviewRecord:
    """A persisted, sanitized review."""

    record_id: int
    source_fingerprint: str
    source: SourceExample
    decision: ReviewDecision
    scores: tuple[ComponentScore, ...]
    rejection_reasons: tuple[RejectionReason, ...]
    reviewed_at: datetime

    def summary(self) -> dict[str, object]:
        """Return a CLI-safe summary without URLs, accounts, or source IDs."""

        return {
            "record_id": self.record_id,
            "source_fingerprint": self.source_fingerprint[:16],
            "platform": self.source.platform,
            "decision": self.decision.value,
            "scores": {
                item.component.value: item.score for item in self.scores
            },
            "rejection_reasons": [
                {
                    "code": reason.code.value,
                    "component": (
                        reason.component.value if reason.component is not None else None
                    ),
                }
                for reason in self.rejection_reasons
            ],
            "reviewed_at": self.reviewed_at.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class AggregateReport:
    """Source-free aggregate calibration statistics."""

    total_reviews: int
    approved: int
    rejected: int
    approval_rate: float | None
    average_scores: Mapping[str, float]
    average_scores_by_decision: Mapping[str, Mapping[str, float]]
    rejection_counts: Mapping[str, int]
    platform_counts: Mapping[str, int]
    oldest_reviewed_at: str | None
    newest_reviewed_at: str | None

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": SCHEMA_VERSION,
            "total_reviews": self.total_reviews,
            "approved": self.approved,
            "rejected": self.rejected,
            "approval_rate": self.approval_rate,
            "average_scores": dict(self.average_scores),
            "average_scores_by_decision": {
                key: dict(value)
                for key, value in self.average_scores_by_decision.items()
            },
            "rejection_counts": dict(self.rejection_counts),
            "platform_counts": dict(self.platform_counts),
            "oldest_reviewed_at": self.oldest_reviewed_at,
            "newest_reviewed_at": self.newest_reviewed_at,
        }


class QualityBenchmarkStore:
    """Concurrency-safe local benchmark database with bounded retention."""

    def __init__(
        self,
        path: Path,
        *,
        max_examples: int = DEFAULT_MAX_EXAMPLES,
        retention_days: int = DEFAULT_RETENTION_DAYS,
    ) -> None:
        if max_examples < 1:
            raise ValueError("max_examples must be at least one")
        if retention_days < 1:
            raise ValueError("retention_days must be at least one")
        expanded = path.expanduser()
        self.path = expanded if expanded.is_absolute() else Path.cwd() / expanded
        self.max_examples = max_examples
        self.retention_days = retention_days
        self._prepare_database()
        self.prune()

    def record(self, review: QualityReview) -> ReviewRecord:
        """Insert or replace a source review and enforce retention atomically."""

        normalized = _sanitize_review(review)
        reviewed_at = normalized.reviewed_at or datetime.now(timezone.utc)
        reviewed_at = reviewed_at.astimezone(timezone.utc)
        cutoff = datetime.now(timezone.utc) - timedelta(days=self.retention_days)
        if reviewed_at < cutoff:
            raise ValueError(
                "reviewed_at falls outside the configured retention window"
            )
        fingerprint = _source_fingerprint(normalized.source)
        source = normalized.source
        scores_json = json.dumps(
            {
                score.component.value: score.score for score in normalized.scores
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        reasons_json = json.dumps(
            [
                {
                    "code": reason.code.value,
                    "component": (
                        reason.component.value if reason.component is not None else None
                    ),
                    "detail": reason.detail,
                }
                for reason in normalized.rejection_reasons
            ],
            sort_keys=True,
            separators=(",", ":"),
        )

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    """
                    INSERT INTO quality_reviews (
                        source_fingerprint, platform, source_id, source_url,
                        origin_account, published_at, duration_seconds, view_count,
                        decision, scores_json, reasons_json, reviewed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(source_fingerprint) DO UPDATE SET
                        platform = excluded.platform,
                        source_id = excluded.source_id,
                        source_url = excluded.source_url,
                        origin_account = excluded.origin_account,
                        published_at = excluded.published_at,
                        duration_seconds = excluded.duration_seconds,
                        view_count = excluded.view_count,
                        decision = excluded.decision,
                        scores_json = excluded.scores_json,
                        reasons_json = excluded.reasons_json,
                        reviewed_at = excluded.reviewed_at
                    """,
                    (
                        fingerprint,
                        source.platform,
                        source.source_id,
                        source.source_url,
                        source.origin_account,
                        _format_optional_datetime(source.published_at),
                        source.duration_seconds,
                        source.view_count,
                        normalized.decision.value,
                        scores_json,
                        reasons_json,
                        reviewed_at.isoformat(),
                    ),
                )
                row = connection.execute(
                    "SELECT * FROM quality_reviews WHERE source_fingerprint = ?",
                    (fingerprint,),
                ).fetchone()
                self._prune_in_transaction(connection)
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        # The upsert and select share one transaction, so this is defensive only.
        if row is None:  # pragma: no cover
            raise RuntimeError("review could not be read after persistence")
        return _row_to_record(row)

    def list_reviews(
        self,
        *,
        limit: int = 100,
        decision: ReviewDecision | None = None,
        platform: str | None = None,
    ) -> list[ReviewRecord]:
        """List newest reviews with optional structured filters."""

        if not 1 <= limit <= self.max_examples:
            raise ValueError(f"limit must be between 1 and {self.max_examples}")
        clauses: list[str] = []
        parameters: list[object] = []
        if decision is not None:
            clauses.append("decision = ?")
            parameters.append(ReviewDecision(decision).value)
        if platform is not None:
            normalized_platform = platform.strip().casefold()
            if not _PLATFORM_PATTERN.fullmatch(normalized_platform):
                raise ValueError("invalid platform filter")
            clauses.append("platform = ?")
            parameters.append(normalized_platform)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        parameters.append(limit)
        with self._connection() as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM quality_reviews
                {where}
                ORDER BY reviewed_at DESC, id DESC
                LIMIT ?
                """,
                parameters,
            ).fetchall()
        return [_row_to_record(row) for row in rows]

    def report(self) -> AggregateReport:
        """Compute aggregate-only benchmark and calibration statistics."""

        records = self.list_reviews(limit=self.max_examples)
        approved = sum(
            record.decision is ReviewDecision.APPROVED for record in records
        )
        rejected = len(records) - approved
        score_values: dict[str, list[float]] = defaultdict(list)
        decision_values: dict[str, dict[str, list[float]]] = defaultdict(
            lambda: defaultdict(list)
        )
        rejection_counts: Counter[str] = Counter()
        platform_counts: Counter[str] = Counter()
        for record in records:
            platform_counts[record.source.platform] += 1
            for score in record.scores:
                component = score.component.value
                score_values[component].append(score.score)
                decision_values[record.decision.value][component].append(score.score)
            rejection_counts.update(
                reason.code.value for reason in record.rejection_reasons
            )

        timestamps = sorted(record.reviewed_at for record in records)
        return AggregateReport(
            total_reviews=len(records),
            approved=approved,
            rejected=rejected,
            approval_rate=(round(approved / len(records), 4) if records else None),
            average_scores=_averages(score_values),
            average_scores_by_decision={
                decision.value: _averages(decision_values.get(decision.value, {}))
                for decision in ReviewDecision
            },
            rejection_counts=dict(sorted(rejection_counts.items())),
            platform_counts=dict(sorted(platform_counts.items())),
            oldest_reviewed_at=(timestamps[0].isoformat() if timestamps else None),
            newest_reviewed_at=(timestamps[-1].isoformat() if timestamps else None),
        )

    def export_report(self, output_path: Path) -> Path:
        """Atomically write a sanitized aggregate report with private permissions."""

        destination = output_path.expanduser()
        if not destination.is_absolute():
            destination = Path.cwd() / destination
        _assert_no_symlinks(destination)
        parent_existed = destination.parent.exists()
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        _assert_no_symlinks(destination)
        if not parent_existed:
            os.chmod(destination.parent, 0o700)
        payload = json.dumps(self.report().to_dict(), indent=2, sort_keys=True) + "\n"
        temp_path = destination.with_name(
            f".{destination.name}.{uuid4().hex}.tmp"
        )
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(temp_path, flags, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, destination)
            os.chmod(destination, 0o600)
            _fsync_directory(destination.parent)
        finally:
            temp_path.unlink(missing_ok=True)
        return destination

    def prune(self) -> int:
        """Remove expired and over-limit reviews in one write transaction."""

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                before = connection.total_changes
                self._prune_in_transaction(connection)
                removed = connection.total_changes - before
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return removed

    def _prune_in_transaction(self, connection: sqlite3.Connection) -> None:
        cutoff = datetime.now(timezone.utc) - timedelta(days=self.retention_days)
        connection.execute(
            "DELETE FROM quality_reviews WHERE reviewed_at < ?", (cutoff.isoformat(),)
        )
        connection.execute(
            """
            DELETE FROM quality_reviews
            WHERE id NOT IN (
                SELECT id FROM quality_reviews
                ORDER BY reviewed_at DESC, id DESC
                LIMIT ?
            )
            """,
            (self.max_examples,),
        )

    def _prepare_database(self) -> None:
        _assert_no_symlinks(self.path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        _assert_no_symlinks(self.path)
        if not self.path.parent.is_dir():
            raise ValueError("quality benchmark parent must be a directory")
        os.chmod(self.path.parent, 0o700)
        flags = os.O_RDWR | os.O_CREAT
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(self.path, flags, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("quality benchmark database must be a regular file")
        finally:
            os.close(fd)
        os.chmod(self.path, 0o600)

        with self._connection() as connection:
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if version not in (0, SCHEMA_VERSION):
                raise RuntimeError(
                    f"unsupported quality benchmark schema version: {version}"
                )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS quality_reviews (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_fingerprint TEXT NOT NULL UNIQUE,
                    platform TEXT NOT NULL,
                    source_id TEXT,
                    source_url TEXT,
                    origin_account TEXT,
                    published_at TEXT,
                    duration_seconds REAL,
                    view_count INTEGER,
                    decision TEXT NOT NULL CHECK (decision IN ('approved', 'rejected')),
                    scores_json TEXT NOT NULL,
                    reasons_json TEXT NOT NULL,
                    reviewed_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS quality_reviews_reviewed_idx
                ON quality_reviews (reviewed_at DESC)
                """
            )
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        _assert_no_symlinks(self.path)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{self.path}{suffix}")
            if sidecar.is_symlink():
                raise ValueError(
                    "quality benchmark SQLite sidecars must not be symlinks"
                )
        connection = sqlite3.connect(
            self.path,
            timeout=30,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA busy_timeout = 30000")
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = FULL")
            self._tighten_permissions()
            yield connection
        finally:
            connection.close()
            self._tighten_permissions()

    def _tighten_permissions(self) -> None:
        if self.path.exists() and not self.path.is_symlink():
            os.chmod(self.path, 0o600)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{self.path}{suffix}")
            if sidecar.exists() and not sidecar.is_symlink():
                os.chmod(sidecar, 0o600)


def _sanitize_review(review: QualityReview) -> QualityReview:
    source = review.source
    sanitized_source = SourceExample(
        platform=source.platform,
        source_id=_sanitize_optional_text(source.source_id),
        source_url=_sanitize_url(source.source_url),
        origin_account=_sanitize_optional_text(source.origin_account),
        published_at=source.published_at,
        duration_seconds=source.duration_seconds,
        view_count=source.view_count,
    )
    reasons = tuple(
        RejectionReason(
            code=reason.code,
            component=reason.component,
            detail=_sanitize_optional_text(reason.detail),
        )
        for reason in review.rejection_reasons
    )
    return QualityReview(
        source=sanitized_source,
        decision=review.decision,
        scores=review.scores,
        rejection_reasons=reasons,
        reviewed_at=review.reviewed_at,
    )


def _sanitize_optional_text(value: str | None) -> str | None:
    if value is None:
        return None
    sanitized = _BEARER_PATTERN.sub("Bearer [redacted]", value)
    sanitized = _TELEGRAM_TOKEN_PATTERN.sub("[redacted-token]", sanitized)
    sanitized = _KNOWN_TOKEN_PATTERN.sub("[redacted-token]", sanitized)
    sanitized = _SECRET_ASSIGNMENT_PATTERN.sub("[redacted-secret]", sanitized)
    sanitized = " ".join(sanitized.split())
    return sanitized[:MAX_TEXT_LENGTH] or None


def _sanitize_url(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        parsed = urlsplit(value)
    except ValueError as exc:
        raise ValueError("source_url is invalid") from exc
    if parsed.scheme.casefold() not in {"http", "https"} or not parsed.hostname:
        raise ValueError("source_url must use http or https")
    host = parsed.hostname.casefold()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("source_url has an invalid port") from exc
    if port is not None:
        host = f"{host}:{port}"
    path = _sanitize_optional_text(parsed.path) or "/"
    return urlunsplit((parsed.scheme.casefold(), host, path, "", ""))


def _source_fingerprint(source: SourceExample) -> str:
    identity = source.source_id or source.source_url
    if identity is None:
        raise ValueError("source identity is missing after sanitization")
    return hashlib.sha256(
        f"{source.platform}\0{identity}".encode("utf-8")
    ).hexdigest()


def _row_to_record(row: sqlite3.Row) -> ReviewRecord:
    scores_payload = json.loads(str(row["scores_json"]))
    reasons_payload = json.loads(str(row["reasons_json"]))
    if not isinstance(scores_payload, dict) or not isinstance(reasons_payload, list):
        raise RuntimeError(
            "quality benchmark database contains invalid structured data"
        )
    scores = tuple(
        ComponentScore(QualityComponent(component), float(score))
        for component, score in sorted(scores_payload.items())
    )
    reasons = tuple(
        RejectionReason(
            code=RejectionCode(reason["code"]),
            component=(
                QualityComponent(reason["component"])
                if reason.get("component") is not None
                else None
            ),
            detail=reason.get("detail"),
        )
        for reason in reasons_payload
    )
    source = SourceExample(
        platform=str(row["platform"]),
        source_id=row["source_id"],
        source_url=row["source_url"],
        origin_account=row["origin_account"],
        published_at=_parse_optional_datetime(row["published_at"]),
        duration_seconds=row["duration_seconds"],
        view_count=row["view_count"],
    )
    reviewed_at = datetime.fromisoformat(str(row["reviewed_at"]))
    if reviewed_at.tzinfo is None:
        raise RuntimeError("stored reviewed_at timestamp is missing a timezone")
    return ReviewRecord(
        record_id=int(row["id"]),
        source_fingerprint=str(row["source_fingerprint"]),
        source=source,
        decision=ReviewDecision(str(row["decision"])),
        scores=scores,
        rejection_reasons=reasons,
        reviewed_at=reviewed_at,
    )


def _averages(values: Mapping[str, Sequence[float]]) -> dict[str, float]:
    return {
        key: round(sum(items) / len(items), 2)
        for key, items in sorted(values.items())
        if items
    }


def _optional_bounded(value: str | None, name: str, limit: int) -> str | None:
    if value is None:
        return None
    normalized = value.strip()
    if not normalized:
        return None
    if len(normalized) > limit:
        raise ValueError(f"{name} must not exceed {limit} characters")
    if "\x00" in normalized:
        raise ValueError(f"{name} must not contain NUL bytes")
    return normalized


def _format_optional_datetime(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat() if value is not None else None


def _parse_optional_datetime(value: object) -> datetime | None:
    if value is None:
        return None
    parsed = datetime.fromisoformat(str(value))
    if parsed.tzinfo is None:
        raise RuntimeError("stored timestamp is missing a timezone")
    return parsed


def _assert_no_symlinks(path: Path) -> None:
    absolute = path if path.is_absolute() else Path.cwd() / path
    current = Path(absolute.anchor)
    for part in absolute.parts[1:]:
        current /= part
        if current.is_symlink():
            raise ValueError(f"quality benchmark path must not use symlinks: {current}")


def _fsync_directory(path: Path) -> None:
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
