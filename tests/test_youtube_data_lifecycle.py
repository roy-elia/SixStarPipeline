"""YouTube API data is reconciled and erased through explicit workflows."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from config import Settings
from models import Platform
from services.oauth_tokens import OAuthTokenStore, YouTubeTokenRecord
from services.youtube_data_lifecycle import YouTubeDataLifecycleService
from services.youtube_performance import (
    YouTubePerformanceSnapshot,
    YouTubePerformanceStore,
)


class StaticTokenSource:
    async def access_token(self) -> str:
        return "test-token"

    async def aclose(self) -> None:
        return None


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "mock_mode": True,
        "youtube_performance_ledger_path": tmp_path / "performance.sqlite",
        "creative_experiment_ledger_path": tmp_path / "experiments.sqlite",
        "youtube_data_lifecycle_receipt_path": tmp_path / "lifecycle.json",
        "oauth_token_store_path": tmp_path / ".secrets" / "tokens.json",
    }
    values.update(overrides)
    return Settings(**values, _env_file=None)


def _record(settings: Settings, video_id: str, fetched_at: datetime) -> None:
    YouTubePerformanceStore(settings).record(
        YouTubePerformanceSnapshot(
            video_id=video_id,
            thread_id=f"thread-{video_id}",
            source_platform=Platform.TIKTOK,
            source_key=f"tiktok:{video_id}",
            window_hours=72,
            published_at=fetched_at - timedelta(hours=72),
            fetched_at=fetched_at,
            views=100,
        )
    )


@pytest.mark.asyncio
async def test_audit_does_not_create_missing_state_files(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    async with YouTubeDataLifecycleService(settings) as service:
        result = service.audit(now=datetime(2026, 9, 11, tzinfo=timezone.utc))

    assert result["stored_snapshots"] == 0
    assert not service.performance_path.exists()
    assert not service.experiment_path.exists()
    assert not service.receipt_path.exists()


@pytest.mark.asyncio
async def test_reconcile_deletes_missing_and_expired_rows(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    now = datetime(2026, 9, 11, tzinfo=timezone.utc)
    _record(settings, "VideoCurrent1", now - timedelta(days=2))
    _record(settings, "VideoMissing1", now - timedelta(days=2))
    _record(settings, "VideoExpired1", now - timedelta(days=31))

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer test-token"
        return httpx.Response(
            200,
            json={"items": [{"id": "VideoCurrent1"}, {"id": "VideoExpired1"}]},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        async with YouTubeDataLifecycleService(
            settings,
            client=client,
            token_source=StaticTokenSource(),  # type: ignore[arg-type]
        ) as service:
            result = await service.reconcile(apply=True, now=now)
            audit = service.audit(now=now)

    assert result["missing_videos"] == 1
    assert result["deleted_missing_snapshots"] == 1
    assert result["deleted_expired_snapshots"] == 1
    assert audit["stored_snapshots"] == 1
    assert audit["reconciliation_due"] is False


@pytest.mark.asyncio
async def test_revoke_and_delete_removes_token_and_performance_data(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    now = datetime(2026, 9, 11, tzinfo=timezone.utc)
    _record(settings, "VideoDelete1", now)
    token_store = OAuthTokenStore(settings.oauth_token_store_path)
    token_store.save(
        YouTubeTokenRecord(
            access_token="access-secret",
            refresh_token="refresh-secret",
            expires_at=now + timedelta(hours=1),
        )
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url == httpx.URL("https://oauth2.googleapis.com/revoke")
        assert request.content == b"token=refresh-secret"
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        async with YouTubeDataLifecycleService(settings, client=client) as service:
            result = await service.revoke_and_delete()

    assert result["provider_revoked"] is True
    assert result["deleted_snapshots"] == 1
    assert token_store.load("youtube") is None
