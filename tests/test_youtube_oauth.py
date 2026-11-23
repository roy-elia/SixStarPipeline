"""Tests for the local YouTube desktop OAuth bootstrap."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import socket
import stat
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from config import Settings
from services.oauth_tokens import OAuthTokenStore
from services.youtube_oauth import (
    DEFAULT_YOUTUBE_OAUTH_SCOPES,
    YOUTUBE_PLAYLIST_SCOPE,
    YouTubeDesktopOAuthService,
)


def _available_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _settings(tmp_path: Path, port: int) -> Settings:
    return Settings(
        mock_mode=True,
        youtube_client_id="youtube-client-id",
        youtube_client_secret="youtube-client-secret",
        youtube_oauth_callback_port=port,
        oauth_token_store_path=tmp_path / "oauth" / "tokens.json",
        _env_file=None,
    )


@pytest.mark.asyncio
async def test_authorization_request_uses_loopback_state_pkce_and_default_scopes(
    tmp_path: Path,
) -> None:
    async with YouTubeDesktopOAuthService(
        settings=_settings(tmp_path, _available_loopback_port())
    ) as service:
        request = service.create_authorization_request()
        parsed = urlsplit(request.url)
        query = parse_qs(parsed.query)

    assert parsed.scheme == "https"
    assert parsed.netloc == "accounts.google.com"
    assert parsed.path == "/o/oauth2/v2/auth"
    assert query["client_id"] == ["youtube-client-id"]
    assert query["scope"] == [" ".join(DEFAULT_YOUTUBE_OAUTH_SCOPES)]
    assert query["access_type"] == ["offline"]
    assert query["prompt"] == ["consent select_account"]
    assert query["state"] == [request.state]
    assert query["code_challenge_method"] == ["S256"]
    assert query["code_challenge"] == [
        base64.urlsafe_b64encode(
            hashlib.sha256(request.code_verifier.encode("ascii")).digest()
        ).rstrip(b"=").decode("ascii")
    ]
    assert "youtube-client-secret" not in request.url


@pytest.mark.asyncio
async def test_playlist_scope_is_requested_only_when_filing_is_enabled(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path, _available_loopback_port()).model_copy(
        update={"youtube_playlist_filing_enabled": True}
    )
    async with YouTubeDesktopOAuthService(settings=settings) as service:
        request = service.create_authorization_request()

    assert request.scopes == (*DEFAULT_YOUTUBE_OAUTH_SCOPES, YOUTUBE_PLAYLIST_SCOPE)
    assert "https://www.googleapis.com/auth/youtube" not in request.scopes


@pytest.mark.asyncio
async def test_callback_exchanges_and_privately_stores_youtube_token(
    tmp_path: Path,
) -> None:
    port = _available_loopback_port()
    settings = _settings(tmp_path, port)
    observed_form: dict[str, list[str]] = {}

    def exchange(request: httpx.Request) -> httpx.Response:
        observed_form.update(parse_qs(request.content.decode("ascii")))
        return httpx.Response(
            200,
            json={
                "access_token": "youtube-access-token-test-only",
                "refresh_token": "youtube-refresh-token-test-only",
                "expires_in": 3600,
                "scope": " ".join(DEFAULT_YOUTUBE_OAUTH_SCOPES),
                "token_type": "Bearer",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(exchange)) as client:
        async with YouTubeDesktopOAuthService(
            settings=settings,
            client=client,
        ) as service:
            request = service.create_authorization_request()
            authorization = asyncio.create_task(
                service.authorize(request, launch_browser=False)
            )
            reader: asyncio.StreamReader | None = None
            writer: asyncio.StreamWriter | None = None
            for _attempt in range(50):
                try:
                    reader, writer = await asyncio.open_connection("127.0.0.1", port)
                    break
                except ConnectionRefusedError:
                    await asyncio.sleep(0.01)
            assert reader is not None and writer is not None
            writer.write(
                (
                    f"GET /callback/?code=temporary-code&state={request.state} "
                    "HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"
                ).encode("ascii")
            )
            await writer.drain()
            response = await reader.read()
            writer.close()
            await writer.wait_closed()
            token = await authorization

    assert response.startswith(b"HTTP/1.1 200 OK")
    assert token.refresh_token == "youtube-refresh-token-test-only"
    assert token.scopes == DEFAULT_YOUTUBE_OAUTH_SCOPES
    assert observed_form["grant_type"] == ["authorization_code"]
    assert observed_form["code"] == ["temporary-code"]
    assert observed_form["code_verifier"] == [request.code_verifier]
    assert observed_form["redirect_uri"] == [request.redirect_uri]
    stored = OAuthTokenStore(settings.oauth_token_store_path).load("youtube")
    assert stored == token
    assert stat.S_IMODE(settings.oauth_token_store_path.stat().st_mode) == 0o600


@pytest.mark.asyncio
async def test_callback_rejects_wrong_state_without_exchanging_token(
    tmp_path: Path,
) -> None:
    port = _available_loopback_port()
    settings = _settings(tmp_path, port)
    exchange_calls = 0

    def exchange(_request: httpx.Request) -> httpx.Response:
        nonlocal exchange_calls
        exchange_calls += 1
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(exchange)) as client:
        async with YouTubeDesktopOAuthService(settings=settings, client=client) as service:
            request = service.create_authorization_request()
            authorization = asyncio.create_task(
                service.authorize(request, launch_browser=False)
            )
            reader: asyncio.StreamReader | None = None
            writer: asyncio.StreamWriter | None = None
            for _attempt in range(50):
                try:
                    reader, writer = await asyncio.open_connection("127.0.0.1", port)
                    break
                except ConnectionRefusedError:
                    await asyncio.sleep(0.01)
            assert reader is not None and writer is not None
            writer.write(
                (
                    "GET /callback/?code=temporary-code&state=wrong-state "
                    "HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"
                ).encode("ascii")
            )
            await writer.drain()
            response = await reader.read()
            writer.close()
            await writer.wait_closed()

            with pytest.raises(Exception, match="could not be verified|state"):
                await authorization

    assert response.startswith(b"HTTP/1.1 400 Bad Request")
    assert exchange_calls == 0
