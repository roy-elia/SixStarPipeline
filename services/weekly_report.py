"""Aggregate one week of pipeline outcomes into a reportable summary.

Reads the two stores that already hold the answer rather than introducing a
third: the Telegram review registry knows what happened to each reviewed render,
and the publish ledger knows why the failures failed.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Sequence

from config import Settings
from models import Platform
from services.audit import AuditService
from services.optimizer_policy import optimizer_metadata_policy_fingerprint
from services.publish_ledger import PublishLedger
from services.reviewer_feedback import sanitize_feedback_text
from services.telegram_format import WeeklySummary
from services.telegram_review_registry import TelegramReviewRegistry


MAX_REASON_LENGTH = 120


@dataclass(frozen=True, slots=True)
class PipelineRunSummary:
    """One week of pipeline work before the Telegram review boundary."""

    period_start: date
    period_end: date
    started: int
    reached_review: int
    stopped_before_review: int
    failure_stages: tuple[tuple[str, int], ...] = field(default=())
    destinations: tuple[Platform, ...] = field(default=())
    metadata_generated: int = 0
    metadata_fallback: int = 0


_PRE_REVIEW_FAILURE_EVENTS = {
    "preflight_failed": "preflight",
    "scout_failed": "discovery",
    "render_blocked": "destination checks",
    "publication_options_failed": "destination checks",
}
_RENDER_FAILURE_STAGES = {
    "source_access": "source access",
    "source_processing": "source processing",
    "watermark_removal": "watermark removal",
    "render": "render",
    "output_validation": "output validation",
}
_REVIEW_EVENTS = frozenset(
    {
        "approval_interrupted",
        "approval_requested",
        "approval_worker_decision",
        "approved_candidate_queued",
        "publish_completed",
    }
)


def weekly_window(now: datetime) -> tuple[date, date]:
    """Return the seven whole days ending yesterday, as inclusive UTC dates.

    Today is excluded because a partial day makes two runs of the same report
    disagree. Run on a Monday this is exactly the Monday-to-Sunday week that
    just ended; run on demand midweek it is still the last seven full days,
    which is what somebody typing /report wants to know.
    """

    if now.tzinfo is None:
        raise ValueError("the weekly window requires a timezone-aware instant")
    end = now.astimezone(timezone.utc).date() - timedelta(days=1)
    return end - timedelta(days=6), end


def build_weekly_summary(
    *,
    registry: TelegramReviewRegistry,
    ledger: PublishLedger,
    destination_platform: Platform | Sequence[Platform],
    now: datetime | None = None,
) -> WeeklySummary:
    """Count the week's review outcomes and explain its failures.

    Takes one destination or several. Asking about one at a time is how a TikTok
    refusal that stopped that whole route stayed invisible in a report that only
    ever asked about YouTube.
    """

    instant = now or datetime.now(timezone.utc)
    start, end = weekly_window(instant)
    since = datetime.combine(start, time.min, tzinfo=timezone.utc)
    until = datetime.combine(end + timedelta(days=1), time.min, tzinfo=timezone.utc)

    destinations = (
        (destination_platform,)
        if isinstance(destination_platform, Platform)
        else tuple(destination_platform)
    )
    counts = registry.status_counts(since=since, until=until)
    reasons = tuple(
        pair
        for destination in destinations
        for pair in ledger.failure_reasons(
            destination_platform=destination,
            since=since,
            until=until,
        )
    )

    return WeeklySummary(
        period_start=start,
        period_end=end,
        total=sum(counts.values()),
        successful=counts.get("published", 0),
        drafted=counts.get("drafted", 0),
        rejected=counts.get("rejected", 0),
        failed=counts.get("failed", 0),
        failure_reasons=_readable_reasons(reasons),
        handoff_expired=ledger.expired_handoff_count(since=since, until=until),
    )


def build_pipeline_run_summary(
    settings: Settings,
    *,
    now: datetime | None = None,
    runs_dir: Path | None = None,
) -> PipelineRunSummary:
    """Count runs that stopped before review, where publish ledgers cannot see.

    The review registry begins at the Telegram boundary and the publish ledger
    begins later still. Discovery and rendering failures therefore need the
    per-thread audit stream, otherwise a week can lose every candidate and the
    report will still claim that nothing failed.
    """

    instant = now or datetime.now(timezone.utc)
    start, end = weekly_window(instant)
    since = datetime.combine(start, time.min, tzinfo=timezone.utc)
    until = datetime.combine(end + timedelta(days=1), time.min, tzinfo=timezone.utc)
    root = AuditService(settings, runs_dir=runs_dir).runs_dir

    started_threads: set[str] = set()
    reviewed_threads: set[str] = set()
    failures: dict[str, str] = {}
    metadata_outcomes: dict[str, bool] = {}
    optimizer_fingerprint = optimizer_metadata_policy_fingerprint()
    destinations: set[Platform] = set()

    try:
        run_dirs = [
            path
            for path in root.iterdir()
            if path.is_dir() and not path.is_symlink() and path.name != "local"
        ]
    except (FileNotFoundError, NotADirectoryError, PermissionError, OSError):
        run_dirs = []

    for run_dir in run_dirs:
        events = _weekly_audit_events(run_dir, since=since, until=until)
        if not events:
            continue
        thread_id = run_dir.name
        for event in events:
            event_thread = str(event.get("thread_id") or thread_id)
            event_type = str(event.get("event_type") or "")
            payload = event.get("payload")
            payload = payload if isinstance(payload, dict) else {}
            if event_type == "pipeline_started":
                started_threads.add(event_thread)
                destination = _platform(payload.get("destination_platform"))
                if destination is not None:
                    destinations.add(destination)
                continue
            if event_type in _REVIEW_EVENTS:
                reviewed_threads.add(event_thread)
                continue
            if event_type == "optimize_completed":
                if payload.get("optimizer_policy_fingerprint") != optimizer_fingerprint:
                    continue
                metadata_outcomes[event_thread] = (
                    payload.get("fallback_used") is True
                    or (
                        payload.get("fallback_used") is None
                        and payload.get("metadata_grounded") is False
                    )
                )
                continue
            stage = _pre_review_failure_stage(event_type, payload)
            if stage is not None:
                failures[event_thread] = stage

    # Ignore orphan events whose run began outside the reporting window. A
    # resumed approval can publish this week from a run started last week; it is
    # a valid publication, but it is not one of this week's pre-review runs.
    reviewed = reviewed_threads & started_threads
    stopped = started_threads - reviewed
    failure_counts = Counter(
        failures.get(thread_id, "unclassified before review")
        for thread_id in stopped
    )
    weekly_metadata_outcomes = {
        thread_id: fallback
        for thread_id, fallback in metadata_outcomes.items()
        if thread_id in started_threads
    }
    return PipelineRunSummary(
        period_start=start,
        period_end=end,
        started=len(started_threads),
        reached_review=len(reviewed),
        stopped_before_review=len(stopped),
        failure_stages=tuple(
            sorted(failure_counts.items(), key=lambda item: (-item[1], item[0]))
        ),
        destinations=tuple(sorted(destinations, key=lambda item: item.value)),
        metadata_generated=len(weekly_metadata_outcomes),
        metadata_fallback=sum(weekly_metadata_outcomes.values()),
    )


def _weekly_audit_events(
    run_dir: Path,
    *,
    since: datetime,
    until: datetime,
) -> list[dict[str, object]]:
    """Read bounded, valid events from one run without trusting its contents."""

    events: list[tuple[datetime, dict[str, object]]] = []
    for path in (run_dir / "events.jsonl.1", run_dir / "events.jsonl"):
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except (FileNotFoundError, OSError):
            continue
        for line in lines:
            try:
                event = json.loads(line)
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(event, dict):
                continue
            observed_at = _timestamp(event.get("timestamp"))
            if observed_at is None or observed_at < since or observed_at >= until:
                continue
            events.append((observed_at, event))
    events.sort(key=lambda item: item[0])
    return [event for _observed_at, event in events]


def _pre_review_failure_stage(
    event_type: str,
    payload: dict[str, object],
) -> str | None:
    if event_type != "render_failed":
        return _PRE_REVIEW_FAILURE_EVENTS.get(event_type)
    failure_kind = str(payload.get("failure_kind") or "").strip()
    if failure_kind in _RENDER_FAILURE_STAGES:
        return _RENDER_FAILURE_STAGES[failure_kind]
    reason = str(payload.get("error_message") or "").casefold()
    if payload.get("source_mark_unrepairable") or "watermark" in reason:
        return "watermark removal"
    return "render"


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _platform(value: object) -> Platform | None:
    try:
        return Platform(str(value))
    except ValueError:
        return None


def _readable_reasons(
    reasons: tuple[tuple[str, int], ...],
) -> tuple[tuple[str, int], ...]:
    """Redact and normalize provider text, then regroup what collapses together.

    Regrouping has to happen after redaction: two errors differing only by the
    token they quoted are the same failure to a reader, and the ledger grouped
    them apart.
    """

    collapsed: Counter[str] = Counter()
    for message, count in reasons:
        readable = sanitize_feedback_text(message, max_length=MAX_REASON_LENGTH)
        if readable:
            collapsed[readable] += count
    return tuple(
        sorted(collapsed.items(), key=lambda item: (-item[1], item[0]))
    )
