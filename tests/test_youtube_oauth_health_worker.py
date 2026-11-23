"""Regression tests for the YouTube OAuth health worker."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from config import Settings
from services.youtube_oauth_health import YouTubeOAuthHealthStore
import youtube_oauth_health_worker as worker


@pytest.mark.asyncio
async def test_health_verdict_uses_post_refresh_token_revision(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    settings = Settings(
        mock_mode=True,
        oauth_refresh_enabled=True,
        youtube_expected_channel_id="UC0000000000000000000000",
        youtube_performance_enabled=False,
        youtube_playlist_filing_enabled=False,
        _env_file=None,
    )
    revisions = iter(("before-refresh", "after-refresh"))

    class FakeTokenStore:
        def __init__(self, _path: object) -> None:
            pass

        def load(self, _provider: str) -> object:
            return SimpleNamespace(
                refresh_token="present",
                scopes=(worker.YOUTUBE_UPLOAD_SCOPE,),
            )

    class FakePublisher:
        def __init__(self, *, settings: Settings) -> None:
            self.settings = settings

        async def __aenter__(self) -> "FakePublisher":
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def fetch_channel_identity(self) -> object:
            return SimpleNamespace(channel_id=settings.youtube_expected_channel_id)

    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(worker, "OAuthTokenStore", FakeTokenStore)
    monkeypatch.setattr(worker, "YouTubeShortsPublisher", FakePublisher)
    monkeypatch.setattr(
        YouTubeOAuthHealthStore,
        "token_revision",
        staticmethod(lambda _settings: next(revisions)),
    )

    assert await worker.main(["--runs-dir", str(tmp_path)]) == 0

    store = YouTubeOAuthHealthStore(settings, runs_dir=tmp_path)
    assert store.current(token_revision="before-refresh") is None
    health = store.current(token_revision="after-refresh")
    assert health is not None
    assert health.ready is True
