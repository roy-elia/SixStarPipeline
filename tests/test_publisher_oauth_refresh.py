"""Hermetic tests for publisher OAuth access-token refresh wiring.

These verify that the YouTube/TikTok publishers obtain a refreshed, rotated and
persisted access token through the existing OAuthTokenManager, fall back to the
static ``*_ACCESS_TOKEN`` env value when refresh is disabled, and fail closed
(never returning a blank/stale token, never leaking the refresh token) when a
refresh is rejected. All token endpoints are mocked with httpx.MockTransport;
no real network calls are made.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from config import Settings
from services.oauth_tokens import (
    AccessTokenSource,
    OAuthRefreshError,
    OAuthTokenManager,
    OAuthTokenStore,
    TikTokOAuthCredentials,
    TikTokTokenRecord,
    YouTubeOAuthCredentials,
    YouTubeTokenRecord,
    build_access_token_source,
)
from services.publisher import TikTokPublisher, YouTubeShortsPublisher


NOW = datetime(2026, 7, 12, 12, 0, tzinfo=timezone.utc)


def _store(tmp_path: Path) -> OAuthTokenStore:
    return OAuthTokenStore(tmp_path / "oauth" / "tokens.json")


def _expired_youtube(**overrides: object) -> YouTubeTokenRecord:
    values: dict[str, object] = {
        "access_token": "old-youtube-access",
        "refresh_token": "old-youtube-refresh",
        "expires_at": NOW + timedelta(minutes=4),
        "scopes": ("youtube.upload",),
    }
    values.update(overrides)
    return YouTubeTokenRecord(**values)  # type: ignore[arg-type]


def _expired_tiktok(**overrides: object) -> TikTokTokenRecord:
    values: dict[str, object] = {
        "access_token": "old-tiktok-access",
        "refresh_token": "old-tiktok-refresh",
        "expires_at": NOW + timedelta(minutes=4),
        "refresh_expires_at": NOW + timedelta(days=30),
        "scopes": ("video.publish",),
        "open_id": "creator-1",
    }
    values.update(overrides)
    return TikTokTokenRecord(**values)  # type: ignore[arg-type]


def _youtube_credentials() -> YouTubeOAuthCredentials:
    return YouTubeOAuthCredentials(
        client_id="youtube-client-id",
        client_secret="youtube-client-secret",
        token_url="https://oauth.example.test/youtube/token",
    )


def _tiktok_credentials() -> TikTokOAuthCredentials:
    return TikTokOAuthCredentials(
        client_key="tiktok-client-key",
        client_secret="tiktok-client-secret",
        token_url="https://oauth.example.test/tiktok/token",
    )


def _mock_settings() -> Settings:
    return Settings(mock_mode=True, _env_file=None)


def _live_settings(tmp_path: Path, **overrides: object) -> Settings:
    base: dict[str, object] = dict(
        mock_mode=False,
        mock_telegram=False,
        telegram_allowed_user_ids={1},
        source_rights_confirmed=True,
        approved_source_accounts={"example_creator_i"},
        render_output_dir=tmp_path,
        _env_file=None,
    )
    base.update(overrides)
    return Settings(**base)


@pytest.mark.asyncio
async def test_youtube_access_token_refreshes_and_rotates(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save(_expired_youtube())

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "access_token": "new-youtube-access",
                "refresh_token": "rotated-youtube-refresh",
                "expires_in": 3600,
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        manager = OAuthTokenManager(store, client=client, clock=lambda: NOW)
        source = AccessTokenSource("youtube", manager, _youtube_credentials())
        publisher = YouTubeShortsPublisher(
            settings=_mock_settings(), client=client, token_source=source
        )
        token = await publisher._access_token()

    assert token == "new-youtube-access"
    persisted = store.load("youtube")
    assert persisted is not None
    assert persisted.access_token == "new-youtube-access"
    assert persisted.refresh_token == "rotated-youtube-refresh"


@pytest.mark.asyncio
async def test_tiktok_access_token_refreshes_and_rotates(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save(_expired_tiktok())

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "access_token": "new-tiktok-access",
                "refresh_token": "rotated-tiktok-refresh",
                "expires_in": 7200,
                "refresh_expires_in": 2_592_000,
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        manager = OAuthTokenManager(store, client=client, clock=lambda: NOW)
        source = AccessTokenSource("tiktok", manager, _tiktok_credentials())
        publisher = TikTokPublisher(
            settings=_mock_settings(), client=client, token_source=source
        )
        token = await publisher._access_token()

    assert token == "new-tiktok-access"
    persisted = store.load("tiktok")
    assert persisted is not None
    assert persisted.access_token == "new-tiktok-access"
    assert persisted.refresh_token == "rotated-tiktok-refresh"


@pytest.mark.asyncio
async def test_youtube_access_token_fails_closed(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save(_expired_youtube())

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "invalid_grant"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        manager = OAuthTokenManager(store, client=client, clock=lambda: NOW)
        source = AccessTokenSource("youtube", manager, _youtube_credentials())
        publisher = YouTubeShortsPublisher(
            settings=_mock_settings(), client=client, token_source=source
        )
        with pytest.raises(OAuthRefreshError) as exc_info:
            await publisher._access_token()

    message = str(exc_info.value)
    # Fail closed: the stored refresh token must never leak into the error.
    assert "old-youtube-refresh" not in message


@pytest.mark.asyncio
async def test_youtube_falls_back_to_static_token(tmp_path: Path) -> None:
    settings = _live_settings(tmp_path, youtube_access_token="tok")
    publisher = YouTubeShortsPublisher(settings=settings)
    try:
        # Refresh disabled (default): no token source is auto-built.
        assert publisher._token_source is None
        assert await publisher._access_token() == "tok"
    finally:
        await publisher.aclose()


@pytest.mark.asyncio
async def test_tiktok_falls_back_to_static_token(tmp_path: Path) -> None:
    settings = _live_settings(tmp_path, tiktok_access_token="tok")
    publisher = TikTokPublisher(settings=settings)
    try:
        assert publisher._token_source is None
        assert await publisher._access_token() == "tok"
    finally:
        await publisher.aclose()


def test_build_source_disabled_returns_none() -> None:
    settings = _mock_settings()  # oauth_refresh_enabled defaults False
    assert build_access_token_source("youtube", settings) is None
    assert build_access_token_source("tiktok", settings) is None


def test_build_source_enabled_empty_store_raises(tmp_path: Path) -> None:
    settings = Settings(
        mock_mode=True,
        _env_file=None,
        oauth_refresh_enabled=True,
        oauth_token_store_path=tmp_path / "oauth" / "tokens.json",
    )
    with pytest.raises(OAuthRefreshError):
        build_access_token_source("youtube", settings)


@pytest.mark.asyncio
async def test_fresh_token_makes_no_http_call(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save(_expired_youtube(expires_at=NOW + timedelta(minutes=10)))
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        manager = OAuthTokenManager(store, client=client, clock=lambda: NOW)
        source = AccessTokenSource("youtube", manager, _youtube_credentials())
        publisher = YouTubeShortsPublisher(
            settings=_mock_settings(), client=client, token_source=source
        )
        token = await publisher._access_token()

    assert token == "old-youtube-access"
    assert calls == 0
