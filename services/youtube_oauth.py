"""Secure local OAuth bootstrap for one YouTube channel."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import secrets
import webbrowser
from dataclasses import dataclass, field
from typing import Sequence
from urllib.parse import parse_qs, urlsplit

import httpx

from config import Settings, get_settings
from services.oauth_tokens import (
    OAuthTokenError,
    OAuthTokenManager,
    OAuthTokenStore,
    YouTubeOAuthCredentials,
    YouTubeTokenRecord,
)


YOUTUBE_AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
DEFAULT_YOUTUBE_OAUTH_SCOPES = (
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
)
YOUTUBE_PLAYLIST_SCOPE = "https://www.googleapis.com/auth/youtube.force-ssl"
_MAX_CALLBACK_HEADER_BYTES = 8 * 1024
_MAX_AUTHORIZATION_CODE_LENGTH = 4096


@dataclass(frozen=True, slots=True)
class YouTubeAuthorizationRequest:
    """Transient authorization URL plus the callback verification secrets."""

    url: str
    state: str = field(repr=False)
    code_verifier: str = field(repr=False)
    redirect_uri: str
    scopes: tuple[str, ...] = ()


class YouTubeDesktopOAuthService:
    """Authorize through Google's loopback callback and populate the token vault."""

    def __init__(
        self,
        settings: Settings | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.credentials = YouTubeOAuthCredentials.from_settings(self.settings)
        self.store = OAuthTokenStore(self.settings.oauth_token_store_path)
        self._manager = OAuthTokenManager(
            self.store,
            client=client,
            timeout=self.settings.request_timeout_seconds,
        )

    async def __aenter__(self) -> "YouTubeDesktopOAuthService":
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._manager.aclose()

    def create_authorization_request(
        self,
        scopes: Sequence[str] | None = None,
    ) -> YouTubeAuthorizationRequest:
        """Create a fresh state- and PKCE-protected Google authorization URL."""

        if scopes is None:
            scopes = DEFAULT_YOUTUBE_OAUTH_SCOPES
            if self.settings.youtube_playlist_filing_enabled:
                scopes = (*scopes, YOUTUBE_PLAYLIST_SCOPE)
        normalized_scopes = _validate_scopes(scopes)
        state = secrets.token_urlsafe(32)
        code_verifier = secrets.token_urlsafe(64)
        if not 43 <= len(code_verifier) <= 128:
            raise OAuthTokenError("YouTube PKCE verifier generation failed")
        redirect_uri = (
            f"http://127.0.0.1:{self.settings.youtube_oauth_callback_port}/callback/"
        )
        code_challenge = base64.urlsafe_b64encode(
            hashlib.sha256(code_verifier.encode("ascii")).digest()
        ).rstrip(b"=").decode("ascii")
        authorization_url = httpx.URL(
            YOUTUBE_AUTHORIZE_URL,
            params={
                "client_id": self.credentials.client_id,
                "response_type": "code",
                "redirect_uri": redirect_uri,
                "scope": " ".join(normalized_scopes),
                "access_type": "offline",
                "prompt": "consent select_account",
                "state": state,
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
            },
        )
        return YouTubeAuthorizationRequest(
            url=str(authorization_url),
            state=state,
            code_verifier=code_verifier,
            redirect_uri=redirect_uri,
            scopes=normalized_scopes,
        )

    async def authorize(
        self,
        request: YouTubeAuthorizationRequest,
        *,
        launch_browser: bool = True,
    ) -> YouTubeTokenRecord:
        """Wait for one valid callback, exchange its code, and store the token."""

        redirect = urlsplit(request.redirect_uri)
        if redirect.scheme != "http" or redirect.hostname != "127.0.0.1":
            raise OAuthTokenError("YouTube OAuth redirect must use the loopback host")
        if redirect.port != self.settings.youtube_oauth_callback_port:
            raise OAuthTokenError("YouTube OAuth callback port does not match settings")

        callback_future: asyncio.Future[str] = asyncio.get_running_loop().create_future()

        async def handle_callback(
            reader: asyncio.StreamReader,
            writer: asyncio.StreamWriter,
        ) -> None:
            await self._handle_callback(
                reader,
                writer,
                expected_path=redirect.path,
                expected_state=request.state,
                callback_future=callback_future,
            )

        try:
            server = await asyncio.start_server(
                handle_callback,
                host="127.0.0.1",
                port=self.settings.youtube_oauth_callback_port,
                limit=_MAX_CALLBACK_HEADER_BYTES,
            )
        except OSError:
            raise OAuthTokenError("YouTube OAuth callback port is unavailable") from None

        async with server:
            if launch_browser:
                await asyncio.to_thread(webbrowser.open, request.url, 2, True)
            try:
                code = await asyncio.wait_for(
                    callback_future,
                    timeout=self.settings.youtube_oauth_callback_timeout_seconds,
                )
            except TimeoutError:
                raise OAuthTokenError("YouTube OAuth callback timed out") from None

        return await self._manager.exchange_youtube_authorization_code(
            self.credentials,
            code=code,
            redirect_uri=request.redirect_uri,
            code_verifier=request.code_verifier,
            scopes=request.scopes,
        )

    @staticmethod
    async def _handle_callback(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        expected_path: str,
        expected_state: str,
        callback_future: asyncio.Future[str],
    ) -> None:
        status = "400 Bad Request"
        body = "Authorization could not be verified. Return to the terminal."
        try:
            raw_headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5.0)
            if len(raw_headers) > _MAX_CALLBACK_HEADER_BYTES:
                raise ValueError("callback headers are too large")
            request_line = raw_headers.split(b"\r\n", 1)[0].decode("ascii")
            method, target, version = request_line.split(" ", 2)
            if method != "GET" or version not in {"HTTP/1.0", "HTTP/1.1"}:
                raise ValueError("unsupported callback request")
            parsed = urlsplit(target)
            if parsed.path != expected_path:
                status = "404 Not Found"
                body = "Not found."
                raise ValueError("unexpected callback path")
            query = parse_qs(
                parsed.query,
                keep_blank_values=True,
                strict_parsing=True,
                max_num_fields=8,
            )
            returned_state = _single_query_value(query, "state")
            if not hmac.compare_digest(returned_state, expected_state):
                raise ValueError("OAuth state did not match")
            if "error" in query:
                if not callback_future.done():
                    callback_future.set_exception(
                        OAuthTokenError("YouTube authorization was declined")
                    )
                body = "YouTube authorization was declined. You can close this tab."
            else:
                code = _single_query_value(query, "code")
                if not code or len(code) > _MAX_AUTHORIZATION_CODE_LENGTH:
                    raise ValueError("invalid authorization code")
                if not callback_future.done():
                    callback_future.set_result(code)
                status = "200 OK"
                body = "YouTube authorization complete. You can close this tab."
        except (asyncio.IncompleteReadError, UnicodeDecodeError, ValueError):
            if not callback_future.done():
                callback_future.set_exception(
                    OAuthTokenError("YouTube OAuth callback could not be verified")
                )
        finally:
            payload = body.encode("utf-8")
            writer.write(
                (
                    f"HTTP/1.1 {status}\r\n"
                    "Content-Type: text/plain; charset=utf-8\r\n"
                    f"Content-Length: {len(payload)}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("ascii")
                + payload
            )
            await writer.drain()
            writer.close()
            await writer.wait_closed()


def _validate_scopes(scopes: Sequence[str]) -> tuple[str, ...]:
    normalized = tuple(scope.strip() for scope in scopes if scope.strip())
    if not normalized or any(len(scope) > 300 for scope in normalized):
        raise OAuthTokenError("YouTube OAuth scopes are invalid")
    if len(set(normalized)) != len(normalized):
        raise OAuthTokenError("YouTube OAuth scopes must be unique")
    return normalized


def _single_query_value(query: dict[str, list[str]], key: str) -> str:
    values = query.get(key)
    if values is None or len(values) != 1 or not values[0]:
        raise ValueError(f"OAuth callback field {key} is invalid")
    return values[0]


__all__ = [
    "DEFAULT_YOUTUBE_OAUTH_SCOPES",
    "YOUTUBE_PLAYLIST_SCOPE",
    "YouTubeAuthorizationRequest",
    "YouTubeDesktopOAuthService",
]
