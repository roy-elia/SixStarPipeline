"""Tests for the weekly pipeline summary and the stores it reads."""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta, timezone

from config import Settings
from models import Platform
from services.publish_ledger import PublishLedger
from services.telegram_review_registry import TelegramReviewLink, TelegramReviewRegistry
from services.audit import AuditService
from services.optimizer_policy import optimizer_metadata_policy_fingerprint
from services.weekly_report import (
    build_pipeline_run_summary,
    build_weekly_summary,
    weekly_window,
)


MONDAY = datetime(2026, 8, 10, 9, 0, tzinfo=timezone.utc)


def _settings(tmp_path, **overrides: object) -> Settings:
    params: dict[str, object] = {
        "telegram_review_registry_path": tmp_path / "telegram-reviews.sqlite",
        "publish_ledger_path": tmp_path / "publish_ledger.sqlite",
        "mock_mode": True,
        "_env_file": None,
    }
    params.update(overrides)
    return Settings(**params)


def _link(message_id: int, status: str, created_at: datetime) -> TelegramReviewLink:
    return TelegramReviewLink(
        message_id=message_id,
        thread_id=f"thread-{message_id}",
        render_id=f"render{message_id:04d}",
        content_sha256=f"{message_id:064x}",
        approved=status != "rejected",
        status=status,
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        created_at=created_at,
    )


def test_a_monday_run_reports_the_week_that_just_ended() -> None:
    """Run on Monday, the trailing seven days are exactly last Mon-Sun."""

    start, end = weekly_window(MONDAY)

    assert start == date(2026, 8, 3)
    assert end == date(2026, 8, 9)
    assert start.weekday() == 0
    assert end.weekday() == 6


def test_an_on_demand_run_reports_the_seven_days_up_to_yesterday() -> None:
    """A midweek /report should describe the last week, not wait for Monday."""

    start, end = weekly_window(datetime(2026, 8, 13, 15, 0, tzinfo=timezone.utc))

    assert start == date(2026, 8, 6)
    assert end == date(2026, 8, 12)


def test_the_summary_counts_each_review_outcome_separately(tmp_path) -> None:
    """A rejection is a decision, not a failure, and must not inflate failures."""

    settings = _settings(tmp_path)
    registry = TelegramReviewRegistry.from_settings(settings)
    inside = MONDAY - timedelta(days=3)
    for message_id, status in (
        (1, "published"),
        (2, "published"),
        (3, "rejected"),
        (4, "failed"),
    ):
        registry.register(_link(message_id, status, inside))

    summary = build_weekly_summary(
        registry=registry,
        ledger=PublishLedger(settings),
        destination_platform=Platform.YOUTUBE_SHORTS,
        now=MONDAY,
    )

    assert summary.total == 4
    assert summary.successful == 2
    assert summary.rejected == 1
    assert summary.failed == 1


def test_reviews_outside_the_window_are_not_counted(tmp_path) -> None:
    settings = _settings(tmp_path)
    registry = TelegramReviewRegistry.from_settings(settings)
    registry.register(_link(1, "published", MONDAY - timedelta(days=3)))
    registry.register(_link(2, "published", MONDAY - timedelta(days=30)))
    registry.register(_link(3, "published", MONDAY))

    summary = build_weekly_summary(
        registry=registry,
        ledger=PublishLedger(settings),
        destination_platform=Platform.YOUTUBE_SHORTS,
        now=MONDAY,
    )

    assert summary.total == 1


def test_an_empty_week_summarizes_to_zeros_rather_than_failing(tmp_path) -> None:
    settings = _settings(tmp_path)

    summary = build_weekly_summary(
        registry=TelegramReviewRegistry.from_settings(settings),
        ledger=PublishLedger(settings),
        destination_platform=Platform.YOUTUBE_SHORTS,
        now=MONDAY,
    )

    assert summary.total == 0
    assert summary.successful == 0
    assert summary.failed == 0
    assert summary.failure_reasons == ()


def test_pre_review_failures_are_counted_from_the_audit_stream(tmp_path) -> None:
    settings = _settings(tmp_path, audit_runs_dir=tmp_path / "audit")
    root = AuditService(settings).runs_dir
    inside = MONDAY - timedelta(days=2)

    def record(thread_id: str, event_type: str, payload: dict[str, object]) -> None:
        run_dir = root / thread_id
        run_dir.mkdir(parents=True, exist_ok=True)
        path = run_dir / "events.jsonl"
        row = {
            "timestamp": inside.isoformat(),
            "thread_id": thread_id,
            "event_type": event_type,
            "stage": "failed",
            "payload": payload,
        }
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row) + "\n")

    for thread_id in ("preflight", "watermark", "reviewed"):
        record(
            thread_id,
            "pipeline_started",
            {"destination_platform": Platform.YOUTUBE_SHORTS.value},
        )
    record("preflight", "preflight_failed", {})
    record(
        "watermark",
        "render_failed",
        {"failure_kind": "watermark_removal"},
    )
    record("reviewed", "approval_interrupted", {})

    summary = build_pipeline_run_summary(settings, now=MONDAY)

    assert summary.started == 3
    assert summary.reached_review == 1
    assert summary.stopped_before_review == 2
    assert dict(summary.failure_stages) == {
        "preflight": 1,
        "watermark removal": 1,
    }
    assert summary.destinations == (Platform.YOUTUBE_SHORTS,)


def test_pipeline_summary_counts_metadata_fallback_once_per_weekly_run(tmp_path) -> None:
    settings = _settings(tmp_path, audit_runs_dir=tmp_path / "audit")
    root = AuditService(settings).runs_dir
    inside = MONDAY - timedelta(days=2)

    def write(thread_id: str, event_type: str, payload: dict[str, object]) -> None:
        run_dir = root / thread_id
        run_dir.mkdir(parents=True, exist_ok=True)
        with (run_dir / "events.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "timestamp": inside.isoformat(),
                        "thread_id": thread_id,
                        "event_type": event_type,
                        "payload": payload,
                    }
                )
                + "\n"
            )

    fingerprint = optimizer_metadata_policy_fingerprint()
    for thread_id in ("fallback", "grounded", "legacy"):
        write(thread_id, "pipeline_started", {})
    write(
        "fallback",
        "optimize_completed",
        {
            "metadata_grounded": False,
            "optimizer_policy_fingerprint": fingerprint,
        },
    )
    write(
        "fallback",
        "optimize_completed",
        {"fallback_used": True, "optimizer_policy_fingerprint": fingerprint},
    )
    write(
        "grounded",
        "optimize_completed",
        {"fallback_used": False, "optimizer_policy_fingerprint": fingerprint},
    )
    write("legacy", "optimize_completed", {"fallback_used": True})
    write("old-run", "optimize_completed", {"fallback_used": True})

    summary = build_pipeline_run_summary(settings, now=MONDAY)

    assert summary.metadata_generated == 2
    assert summary.metadata_fallback == 1


def test_pipeline_summary_excludes_local_and_out_of_window_runs(tmp_path) -> None:
    settings = _settings(tmp_path, audit_runs_dir=tmp_path / "audit")
    root = AuditService(settings).runs_dir
    for thread_id, observed_at in (
        ("local", MONDAY - timedelta(days=2)),
        ("old", MONDAY - timedelta(days=20)),
    ):
        run_dir = root / thread_id
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "events.jsonl").write_text(
            json.dumps(
                {
                    "timestamp": observed_at.isoformat(),
                    "thread_id": thread_id,
                    "event_type": "pipeline_started",
                    "payload": {
                        "destination_platform": Platform.YOUTUBE_SHORTS.value
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )

    summary = build_pipeline_run_summary(settings, now=MONDAY)

    assert summary.started == 0
    assert summary.failure_stages == ()


def _record_failure(
    ledger: PublishLedger,
    *,
    index: int,
    message: str,
    updated_at: datetime,
    destination: Platform = Platform.YOUTUBE_SHORTS,
) -> None:
    ledger.claim(
        thread_id=f"thread-{index}",
        source_platform=Platform.TIKTOK,
        source_key=f"source-{index}",
        destination_platform=destination,
        render_id=f"render{index:04d}",
        content_sha256=f"{index:064x}",
    )
    ledger.mark_needs_reconciliation(
        f"thread-{index}",
        destination,
        f"render{index:04d}",
        message,
    )
    # updated_at is stamped at write time, so reaching the window boundary at
    # all means backdating the row the way a real prior week would have.
    connection = sqlite3.connect(ledger.path)
    try:
        connection.execute(
            "UPDATE publish_attempts SET updated_at = ? WHERE thread_id = ?",
            (updated_at.isoformat(), f"thread-{index}"),
        )
        connection.commit()
    finally:
        connection.close()


def test_failures_are_grouped_by_reason_so_the_report_explains_itself(
    tmp_path,
) -> None:
    settings = _settings(tmp_path)
    ledger = PublishLedger(settings)
    inside = MONDAY - timedelta(days=2)
    _record_failure(ledger, index=1, message="quota exceeded", updated_at=inside)
    _record_failure(ledger, index=2, message="quota exceeded", updated_at=inside)
    _record_failure(ledger, index=3, message="upload timeout", updated_at=inside)

    summary = build_weekly_summary(
        registry=TelegramReviewRegistry.from_settings(settings),
        ledger=ledger,
        destination_platform=Platform.YOUTUBE_SHORTS,
        now=MONDAY,
    )

    assert dict(summary.failure_reasons) == {"quota exceeded": 2, "upload timeout": 1}


def test_failures_from_an_earlier_week_stay_out_of_this_report(tmp_path) -> None:
    settings = _settings(tmp_path)
    ledger = PublishLedger(settings)
    _record_failure(
        ledger, index=1, message="quota exceeded", updated_at=MONDAY - timedelta(days=2)
    )
    _record_failure(
        ledger, index=2, message="ancient bug", updated_at=MONDAY - timedelta(days=40)
    )

    summary = build_weekly_summary(
        registry=TelegramReviewRegistry.from_settings(settings),
        ledger=ledger,
        destination_platform=Platform.YOUTUBE_SHORTS,
        now=MONDAY,
    )

    assert dict(summary.failure_reasons) == {"quota exceeded": 1}


def test_expired_inbox_handoffs_are_operator_follow_up_not_failure_reasons(
    tmp_path,
) -> None:
    settings = _settings(tmp_path)
    ledger = PublishLedger(settings)
    ledger.claim(
        thread_id="expired",
        source_platform=Platform.YOUTUBE_SHORTS,
        source_key="youtube_shorts:expired",
        destination_platform=Platform.TIKTOK,
        render_id="render-expired",
        content_sha256="e" * 64,
    )
    ledger.mark_drafted(
        "expired",
        Platform.TIKTOK,
        "render-expired",
        "v_inbox_file~v2.expired",
    )
    ledger.record_draft_handoff_status(
        thread_id="expired",
        render_id="render-expired",
        publish_id="v_inbox_file~v2.expired",
        handoff_status="EXPIRED",
    )
    with sqlite3.connect(ledger.path) as connection:
        connection.execute(
            "UPDATE publish_attempts SET updated_at = ? WHERE thread_id = ?",
            ((MONDAY - timedelta(days=2)).isoformat(), "expired"),
        )

    summary = build_weekly_summary(
        registry=TelegramReviewRegistry.from_settings(settings),
        ledger=ledger,
        destination_platform=(Platform.YOUTUBE_SHORTS, Platform.TIKTOK),
        now=MONDAY,
    )

    assert summary.handoff_expired == 1
    assert summary.failure_reasons == ()


def test_a_credential_in_a_failure_reason_never_reaches_the_report(tmp_path) -> None:
    """Provider errors echo request context, and this text is sent to a chat."""

    settings = _settings(tmp_path)
    ledger = PublishLedger(settings)
    _record_failure(
        ledger,
        index=1,
        message="refused for Bearer ya29.a0AfB_secretvalue",
        updated_at=MONDAY - timedelta(days=2),
    )

    summary = build_weekly_summary(
        registry=TelegramReviewRegistry.from_settings(settings),
        ledger=ledger,
        destination_platform=Platform.YOUTUBE_SHORTS,
        now=MONDAY,
    )

    reasons = dict(summary.failure_reasons)
    assert "ya29.a0AfB_secretvalue" not in str(reasons)
    assert any("[redacted]" in reason for reason in reasons)


def test_the_window_is_carried_into_the_summary_for_the_report_header(
    tmp_path,
) -> None:
    settings = _settings(tmp_path)

    summary = build_weekly_summary(
        registry=TelegramReviewRegistry.from_settings(settings),
        ledger=PublishLedger(settings),
        destination_platform=Platform.YOUTUBE_SHORTS,
        now=MONDAY,
    )

    assert summary.period_start == date(2026, 8, 3)
    assert summary.period_end == date(2026, 8, 9)


def test_failure_reasons_can_span_both_publishing_routes(tmp_path) -> None:
    """A TikTok refusal and a YouTube timeout are both this week's failures.

    Summarizing one destination at a time hid the 403 that stopped the whole
    TikTok route, because the report only ever asked about YouTube.
    """

    settings = _settings(tmp_path)
    ledger = PublishLedger(settings)
    inside = MONDAY - timedelta(days=2)
    _record_failure(ledger, index=1, message="quota exceeded", updated_at=inside)
    _record_failure(
        ledger,
        index=2,
        message="403 unaudited_client",
        updated_at=inside,
        destination=Platform.TIKTOK,
    )

    summary = build_weekly_summary(
        registry=TelegramReviewRegistry.from_settings(settings),
        ledger=ledger,
        destination_platform=(Platform.YOUTUBE_SHORTS, Platform.TIKTOK),
        now=MONDAY,
    )

    assert dict(summary.failure_reasons) == {
        "quota exceeded": 1,
        "403 unaudited_client": 1,
    }


def test_a_single_destination_still_works_unwrapped(tmp_path) -> None:
    settings = _settings(tmp_path)
    ledger = PublishLedger(settings)
    _record_failure(
        ledger, index=1, message="quota exceeded", updated_at=MONDAY - timedelta(days=2)
    )

    summary = build_weekly_summary(
        registry=TelegramReviewRegistry.from_settings(settings),
        ledger=ledger,
        destination_platform=Platform.YOUTUBE_SHORTS,
        now=MONDAY,
    )

    assert dict(summary.failure_reasons) == {"quota exceeded": 1}


def test_drafts_are_counted_apart_from_publications(tmp_path) -> None:
    """A draft is not a visible post, so the digest must not bank it as one.

    Counting it under 'successful' would report an audience the video does not
    have; dropping it entirely would leave the total larger than its own parts.
    """

    settings = _settings(tmp_path)
    registry = TelegramReviewRegistry.from_settings(settings)
    inside = MONDAY - timedelta(days=3)
    for message_id, status in (
        (1, "published"),
        (2, "drafted"),
        (3, "failed"),
    ):
        registry.register(_link(message_id, status, inside))

    summary = build_weekly_summary(
        registry=registry,
        ledger=PublishLedger(settings),
        destination_platform=Platform.YOUTUBE_SHORTS,
        now=MONDAY,
    )

    assert summary.successful == 1
    assert summary.drafted == 1
    assert summary.failed == 1
    assert summary.total == summary.successful + summary.drafted + summary.failed
