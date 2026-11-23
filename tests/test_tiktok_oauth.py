"""Tests for the local TikTok desktop OAuth bootstrap."""

from __future__ import annotations

import asyncio
import hashlib
import socket
import stat
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from config import Settings
from services.oauth_tokens import OAuthTokenError, OAuthTokenStore
from services.tiktok_oauth import TikTokDesktopOAuthService


def _available_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _settings(
    tmp_path: Path,
    port: int = 3455,
    *,
    tunneled: bool = False,
) -> Settings:
    redirect_uri = (
        "https://unit-test.trycloudflare.com/callback/"
        if tunneled
        else f"http://127.0.0.1:{port}/callback/"
    )
    return Settings(
        mock_mode=True,
        tiktok_client_key="test-client-key",
        tiktok_client_secret="test-client-secret",
        tiktok_oauth_redirect_uri=redirect_uri,
        tiktok_oauth_callback_port=port,
        oauth_token_store_path=tmp_path / "oauth" / "tokens.json",
        _env_file=None,
    )


@pytest.mark.asyncio
async def test_authorization_request_uses_state_and_tiktok_desktop_pkce(
    tmp_path,
) -> None:
    async with TikTokDesktopOAuthService(settings=_settings(tmp_path)) as service:
        request = service.create_authorization_request()
        parsed = urlsplit(request.url)
        query = parse_qs(parsed.query)

        assert parsed.scheme == "https"
        assert parsed.netloc == "www.tiktok.com"
        assert parsed.path == "/v2/auth/authorize/"
        assert query["client_key"] == ["test-client-key"]
        assert query["scope"] == ["video.publish"]
        assert query["state"] == [request.state]
        assert query["code_challenge_method"] == ["S256"]
        assert query["code_challenge"] == [
            hashlib.sha256(request.code_verifier.encode("ascii")).hexdigest()
        ]
        assert "test-client-secret" not in request.url


@pytest.mark.asyncio
@pytest.mark.parametrize("tunneled", [False, True])
async def test_callback_exchanges_and_privately_stores_token(
    tmp_path,
    tunneled: bool,
) -> None:
    port = _available_loopback_port()
    settings = _settings(tmp_path, port, tunneled=tunneled)
    observed_form: dict[str, list[str]] = {}

    def exchange(request: httpx.Request) -> httpx.Response:
        nonlocal observed_form
        observed_form = parse_qs(request.content.decode("ascii"))
        return httpx.Response(
            200,
            json={
                "access_token": "access-token-test-only",
                "refresh_token": "refresh-token-test-only",
                "expires_in": 86400,
                "refresh_expires_in": 31536000,
                "scope": "video.publish",
                "token_type": "Bearer",
                "open_id": "open-id-test-only",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(exchange)) as client:
        async with TikTokDesktopOAuthService(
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
    assert token.scopes == ("video.publish",)
    assert observed_form["grant_type"] == ["authorization_code"]
    assert observed_form["code"] == ["temporary-code"]
    assert observed_form["code_verifier"] == [request.code_verifier]
    assert observed_form["redirect_uri"] == [settings.tiktok_oauth_redirect_uri]
    stored = OAuthTokenStore(settings.oauth_token_store_path).load("tiktok")
    assert stored == token
    assert stat.S_IMODE(settings.oauth_token_store_path.stat().st_mode) == 0o600


def _exchange_transport(observed: dict[str, list[str]]) -> httpx.MockTransport:
    def exchange(request: httpx.Request) -> httpx.Response:
        observed.update(parse_qs(request.content.decode("ascii")))
        return httpx.Response(
            200,
            json={
                "access_token": "access-token-test-only",
                "refresh_token": "refresh-token-test-only",
                "expires_in": 86400,
                "refresh_expires_in": 31536000,
                "scope": "video.publish,video.upload",
                "token_type": "Bearer",
                "open_id": "open-id-test-only",
            },
        )

    return httpx.MockTransport(exchange)


@pytest.mark.asyncio
async def test_pasted_redirect_url_exchanges_without_a_listening_callback(
    tmp_path,
) -> None:
    """The redirect host may be dead; the code is still in the pasted URL.

    A Cloudflare quick tunnel loses its hostname on every restart, so the
    registered redirect URI is routinely unreachable. The browser still lands
    on it carrying ?code=, which is all the exchange needs.
    """

    settings = _settings(tmp_path, tunneled=True)
    observed: dict[str, list[str]] = {}

    async with httpx.AsyncClient(transport=_exchange_transport(observed)) as client:
        async with TikTokDesktopOAuthService(settings=settings, client=client) as service:
            request = service.create_authorization_request(
                ["user.info.basic", "video.publish", "video.upload"]
            )
            token = await service.authorize_with_redirect_url(
                request,
                "https://unit-test.trycloudflare.com/callback/"
                f"?code=temporary-code&state={request.state}",
            )

    assert token.scopes == ("video.publish", "video.upload")
    assert observed["code"] == ["temporary-code"]
    assert observed["code_verifier"] == [request.code_verifier]
    assert observed["redirect_uri"] == [settings.tiktok_oauth_redirect_uri]
    assert OAuthTokenStore(settings.oauth_token_store_path).load("tiktok") == token


@pytest.mark.asyncio
async def test_pasted_redirect_url_rejects_a_mismatched_state(tmp_path) -> None:
    settings = _settings(tmp_path, tunneled=True)

    async with TikTokDesktopOAuthService(settings=settings) as service:
        request = service.create_authorization_request()
        with pytest.raises(OAuthTokenError, match="state"):
            await service.authorize_with_redirect_url(
                request,
                "https://unit-test.trycloudflare.com/callback/"
                "?code=temporary-code&state=not-the-issued-state",
            )

    assert not settings.oauth_token_store_path.exists()


@pytest.mark.asyncio
async def test_pasted_redirect_url_reports_a_declined_authorization(tmp_path) -> None:
    settings = _settings(tmp_path, tunneled=True)

    async with TikTokDesktopOAuthService(settings=settings) as service:
        request = service.create_authorization_request()
        with pytest.raises(OAuthTokenError, match="declined"):
            await service.authorize_with_redirect_url(
                request,
                "https://unit-test.trycloudflare.com/callback/"
                f"?error=access_denied&state={request.state}",
            )


@pytest.mark.asyncio
async def test_pasted_redirect_url_rejects_a_foreign_redirect_target(tmp_path) -> None:
    settings = _settings(tmp_path, tunneled=True)

    async with TikTokDesktopOAuthService(settings=settings) as service:
        request = service.create_authorization_request()
        with pytest.raises(OAuthTokenError, match="redirect"):
            await service.authorize_with_redirect_url(
                request,
                f"https://attacker.example/callback/?code=c&state={request.state}",
            )


def test_settings_reject_non_loopback_tiktok_callback(tmp_path) -> None:
    with pytest.raises(ValueError, match="must be a loopback callback"):
        Settings(
            mock_mode=True,
            tiktok_oauth_redirect_uri="https://example.com/callback/",
            oauth_token_store_path=tmp_path / "oauth" / "tokens.json",
            _env_file=None,
        )
