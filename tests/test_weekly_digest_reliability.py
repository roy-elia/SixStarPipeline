"""Tests that the one weekly digest also explains what the pipeline dropped."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from config import Settings
from models import Platform
from services.publish_ledger import PublishLedger
from services.telegram_review_registry import TelegramReviewLink, TelegramReviewRegistry
from services.weekly_digest import MAX_REPORTED_FAILURE_REASONS, build_digest
from services.weekly_report import PipelineRunSummary


MONDAY = datetime(2026, 8, 10, 9, 0, tzinfo=timezone.utc)


@pytest.fixture()
def settings(tmp_path) -> Settings:
    return Settings(
        telegram_review_registry_path=tmp_path / "telegram-reviews.sqlite",
        publish_ledger_path=tmp_path / "publish_ledger.sqlite",
        competitor_intelligence_ledger_path=tmp_path / "competitor.sqlite",
        youtube_performance_ledger_path=tmp_path / "performance.sqlite",
        render_telemetry_path=tmp_path / "render-telemetry.sqlite",
        audit_runs_dir=tmp_path / "audit",
        mock_mode=True,
        _env_file=None,
    )


def _register(registry: TelegramReviewRegistry, message_id: int, status: str) -> None:
    registry.register(
        TelegramReviewLink(
            message_id=message_id,
            thread_id=f"thread-{message_id}",
            render_id=f"remotion-{message_id:012x}",
            content_sha256=f"{message_id:064x}",
            approved=status != "rejected",
            status=status,
            source_platform=Platform.TIKTOK,
            destination_platform=Platform.YOUTUBE_SHORTS,
            created_at=MONDAY - timedelta(days=3),
        )
    )


def _fail(
    ledger: PublishLedger,
    index: int,
    message: str,
    destination: Platform = Platform.YOUTUBE_SHORTS,
) -> None:
    ledger.claim(
        thread_id=f"t{index}",
        source_platform=Platform.TIKTOK,
        source_key=f"s{index}",
        destination_platform=destination,
        render_id=f"r{index:04d}",
        content_sha256=f"{index:064x}",
    )
    ledger.mark_needs_reconciliation(f"t{index}", destination, f"r{index:04d}", message)
    connection = sqlite3.connect(ledger.path)
    try:
        connection.execute(
            "UPDATE publish_attempts SET updated_at = ? WHERE thread_id = ?",
            ((MONDAY - timedelta(days=2)).isoformat(), f"t{index}"),
        )
        connection.commit()
    finally:
        connection.close()


def _digest(settings: Settings):
    return build_digest(
        settings,
        now=MONDAY,
        review_registry=TelegramReviewRegistry.from_settings(settings),
        publish_ledger=PublishLedger(settings),
    )


def test_the_digest_carries_one_reliability_section(settings) -> None:
    """One message, not two: the reliability numbers join the same digest."""

    registry = TelegramReviewRegistry.from_settings(settings)
    _register(registry, 1, "published")
    _register(registry, 2, "failed")

    titles = [section.title for section in _digest(settings).sections]

    assert titles.count("What failed") == 1


def test_the_reliability_section_names_why_the_failures_failed(settings) -> None:
    registry = TelegramReviewRegistry.from_settings(settings)
    _register(registry, 1, "failed")
    ledger = PublishLedger(settings)
    _fail(ledger, 1, "quota exceeded")

    message = _digest(settings).as_message()

    assert "quota exceeded" in message


def test_a_refusal_on_either_route_reaches_the_digest(settings) -> None:
    """The TikTok 403 stopped that whole route and never appeared in a report."""

    ledger = PublishLedger(settings)
    _fail(ledger, 1, "quota exceeded", Platform.YOUTUBE_SHORTS)
    _fail(ledger, 2, "403 unaudited_client", Platform.TIKTOK)

    message = _digest(settings).as_message()

    assert "quota exceeded" in message
    assert "403 unaudited_client" in message


def test_rejections_are_counted_apart_from_failures(settings) -> None:
    registry = TelegramReviewRegistry.from_settings(settings)
    _register(registry, 1, "rejected")
    _register(registry, 2, "failed")

    lines = " ".join(
        line
        for section in _digest(settings).sections
        if section.title == "What failed"
        for line in section.lines
    )

    assert "rejected" in lines.casefold()
    assert "failed" in lines.casefold()


def test_a_week_with_nothing_wrong_says_so_rather_than_showing_a_blank(
    settings,
) -> None:
    registry = TelegramReviewRegistry.from_settings(settings)
    _register(registry, 1, "published")

    lines = [
        line
        for section in _digest(settings).sections
        if section.title == "What failed"
        for line in section.lines
    ]

    assert lines
    assert any("0 failed" in line.casefold() for line in lines)


def test_the_digest_counts_failures_before_review(settings) -> None:
    pipeline = PipelineRunSummary(
        period_start=(MONDAY - timedelta(days=7)).date(),
        period_end=(MONDAY - timedelta(days=1)).date(),
        started=10,
        reached_review=2,
        stopped_before_review=8,
        failure_stages=(("watermark removal", 6), ("discovery", 2)),
        destinations=(Platform.YOUTUBE_SHORTS,),
    )

    message = build_digest(
        settings,
        now=MONDAY,
        pipeline_summary=pipeline,
    ).as_message()

    assert "before review: 8 of 10 runs stopped; 2 reached review" in message
    assert "6x  watermark removal" in message
    assert "Fix rendering losses before tuning metadata" in message
    assert "6 of 8 runs that reached rendering or review" in message


def test_the_digest_recommends_source_review_after_repeated_discovery_stops(
    settings,
) -> None:
    pipeline = PipelineRunSummary(
        period_start=(MONDAY - timedelta(days=7)).date(),
        period_end=(MONDAY - timedelta(days=1)).date(),
        started=9,
        reached_review=6,
        stopped_before_review=3,
        failure_stages=(("discovery", 3),),
    )

    message = build_digest(
        settings,
        now=MONDAY,
        pipeline_summary=pipeline,
    ).as_message()

    assert "Review the active source pool before tuning creative" in message
    assert "3 of 9 scheduled runs stopped in discovery" in message


def test_the_digest_recommends_fixing_frequent_metadata_fallback(settings) -> None:
    pipeline = PipelineRunSummary(
        period_start=(MONDAY - timedelta(days=7)).date(),
        period_end=(MONDAY - timedelta(days=1)).date(),
        started=5,
        reached_review=5,
        stopped_before_review=0,
        metadata_generated=5,
        metadata_fallback=4,
    )

    message = build_digest(
        settings,
        now=MONDAY,
        pipeline_summary=pipeline,
    ).as_message()

    assert "Fix metadata grounding before testing titles" in message
    assert "4 of 5 optimization runs used fallback copy" in message


def test_the_digest_still_builds_without_a_registry(settings) -> None:
    """build_digest is called from a worker that may not pass every store."""

    report = build_digest(settings, now=MONDAY)

    assert report.as_message()


def test_a_long_tail_of_reasons_is_capped_and_the_remainder_counted(settings) -> None:
    """Twenty one-off reasons is not a section anybody reads to the end."""

    ledger = PublishLedger(settings)
    for index in range(9):
        _fail(ledger, index, f"distinct failure {index}")

    lines = [
        line
        for section in _digest(settings).sections
        if section.title == "What failed"
        for line in section.lines
    ]
    reason_lines = [line for line in lines if line.startswith("1x")]

    assert len(reason_lines) == MAX_REPORTED_FAILURE_REASONS
    assert any("+4 more" in line for line in lines)


def test_the_counts_line_accounts_for_drafts(settings: Settings) -> None:
    """Drafts left the counts line not adding up to the reviews behind it.

    A draft is neither a failure nor a publication, so without its own term the
    line silently drops it and the reader cannot reconcile the numbers.
    """

    registry = TelegramReviewRegistry.from_settings(settings)
    ledger = PublishLedger(settings=settings)
    _register(registry, 1, "published")
    _register(registry, 2, "drafted")
    _register(registry, 3, "rejected")
    _fail(ledger, 4, "HTTP 500 Server Error")
    _register(registry, 4, "failed")

    message = build_digest(settings, now=MONDAY).as_message()

    assert "1 failed, 1 rejected, 1 drafted, 1 published" in message
