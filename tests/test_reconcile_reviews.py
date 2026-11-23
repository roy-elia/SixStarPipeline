from __future__ import annotations

from datetime import datetime, timedelta, timezone

from config import Settings
from models import Platform
from reconcile_reviews import plan_reconciliation
from services.publish_ledger import PublishLedger
from services.telegram_review_registry import TelegramReviewLink, TelegramReviewRegistry


NOW = datetime(2026, 9, 11, 12, 0, tzinfo=timezone.utc)


def _settings(tmp_path) -> Settings:
    return Settings(
        mock_mode=True,
        audit_runs_dir=tmp_path / "runs",
        telegram_review_registry_path=tmp_path / "runs" / "reviews.sqlite",
        publish_ledger_path=tmp_path / "runs" / "publish.sqlite",
        candidate_queue_path=tmp_path / "runs" / "queue.sqlite",
        _env_file=None,
    )


def _register(settings: Settings, *, created_at: datetime) -> None:
    TelegramReviewRegistry.from_settings(settings).register(
        TelegramReviewLink(
            message_id=10,
            thread_id="thread-1",
            render_id="remotion-a1b2c3d4e5f6",
            content_sha256="a" * 64,
            approved=True,
            status="pending",
            source_platform=Platform.TIKTOK,
            destination_platform=Platform.YOUTUBE_SHORTS,
            created_at=created_at,
        )
    )


def test_reconciliation_preview_does_not_change_a_stale_review(tmp_path) -> None:
    settings = _settings(tmp_path)
    _register(settings, created_at=NOW - timedelta(days=2))

    changes = plan_reconciliation(settings, runs_dir=tmp_path / "runs", now=NOW)

    assert [item.proposed_status for item in changes] == ["expired"]
    assert TelegramReviewRegistry.from_settings(settings).get(10).status == "pending"


def test_reconciliation_applies_a_confirmed_publish_ledger_result(tmp_path) -> None:
    settings = _settings(tmp_path)
    _register(settings, created_at=NOW - timedelta(hours=2))
    ledger = PublishLedger(settings, runs_dir=tmp_path / "runs")
    ledger.claim(
        thread_id="thread-1",
        source_platform=Platform.TIKTOK,
        source_key="tiktok:source-1",
        destination_platform=Platform.YOUTUBE_SHORTS,
        render_id="remotion-a1b2c3d4e5f6",
        content_sha256="a" * 64,
    )
    ledger.mark_success(
        "thread-1",
        Platform.YOUTUBE_SHORTS,
        "remotion-a1b2c3d4e5f6",
        "https://youtube.example/short",
    )

    changes = plan_reconciliation(
        settings,
        runs_dir=tmp_path / "runs",
        now=NOW,
        apply=True,
    )

    assert [item.reason_code for item in changes] == ["publish_ledger"]
    registry = TelegramReviewRegistry(
        tmp_path / "runs" / settings.telegram_review_registry_path.name
    )
    assert registry.get(10).status == "published"
