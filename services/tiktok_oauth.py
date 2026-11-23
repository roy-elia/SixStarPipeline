"""Secure local OAuth bootstrap for one TikTok creator account."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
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
    TikTokOAuthCredentials,
    TikTokTokenRecord,
)


TIKTOK_AUTHORIZE_URL = "https://www.tiktok.com/v2/auth/authorize/"
DEFAULT_TIKTOK_OAUTH_SCOPES = ("video.publish",)
_SCOPE_PATTERN = re.compile(r"^[a-z0-9._]+$")
_MAX_CALLBACK_HEADER_BYTES = 8 * 1024
_MAX_AUTHORIZATION_CODE_LENGTH = 4096


@dataclass(frozen=True, slots=True)
class TikTokAuthorizationRequest:
    """Transient desktop authorization URL plus its CSRF and PKCE secrets."""

    url: str
    state: str = field(repr=False)
    code_verifier: str = field(repr=False)
    scopes: tuple[str, ...] = ()


class TikTokDesktopOAuthService:
    """Authorize through a local callback and populate the private token vault."""

    def __init__(
        self,
        settings: Settings | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.credentials = TikTokOAuthCredentials.from_settings(self.settings)
        self.store = OAuthTokenStore(self.settings.oauth_token_store_path)
        self._manager = OAuthTokenManager(
            self.store,
            client=client,
            timeout=self.settings.request_timeout_seconds,
        )

    async def __aenter__(self) -> "TikTokDesktopOAuthService":
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._manager.aclose()

    def create_authorization_request(
        self,
        scopes: Sequence[str] = DEFAULT_TIKTOK_OAUTH_SCOPES,
    ) -> TikTokAuthorizationRequest:
        """Create a fresh CSRF state and TikTok-specific desktop PKCE challenge."""

        normalized_scopes = _validate_scopes(scopes)
        state = secrets.token_urlsafe(32)
        code_verifier = secrets.token_urlsafe(64)
        if not 43 <= len(code_verifier) <= 128:
            raise OAuthTokenError("TikTok PKCE verifier generation failed")
        code_challenge = hashlib.sha256(code_verifier.encode("ascii")).hexdigest()
        authorization_url = httpx.URL(
            TIKTOK_AUTHORIZE_URL,
            params={
                "client_key": self.credentials.client_key,
                "response_type": "code",
                "scope": ",".join(normalized_scopes),
                "redirect_uri": self.settings.tiktok_oauth_redirect_uri,
                "state": state,
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
            },
        )
        return TikTokAuthorizationRequest(
            url=str(authorization_url),
            state=state,
            code_verifier=code_verifier,
            scopes=normalized_scopes,
        )

    async def authorize(
        self,
        request: TikTokAuthorizationRequest,
        *,
        launch_browser: bool = True,
    ) -> TikTokTokenRecord:
        """Wait for one valid callback, exchange its code, and store the token."""

        redirect = urlsplit(self.settings.tiktok_oauth_redirect_uri)
        if redirect.hostname == "127.0.0.1" and redirect.port is not None:
            callback_port = redirect.port
        elif (
            redirect.scheme == "https"
            and redirect.hostname is not None
            and redirect.hostname.endswith(".trycloudflare.com")
            and redirect.port in {None, 443}
        ):
            callback_port = self.settings.tiktok_oauth_callback_port
        else:
            raise OAuthTokenError("TikTok OAuth redirect is not a trusted callback URL")
        callback_future: asyncio.Future[str] = (
            asyncio.get_running_loop().create_future()
        )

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
                port=callback_port,
                limit=_MAX_CALLBACK_HEADER_BYTES,
            )
        except OSError:
            raise OAuthTokenError("TikTok OAuth callback port is unavailable") from None

        async with server:
            if launch_browser:
                await asyncio.to_thread(webbrowser.open, request.url, 2, True)
            try:
                code = await asyncio.wait_for(
                    callback_future,
                    timeout=self.settings.tiktok_oauth_callback_timeout_seconds,
                )
            except TimeoutError:
                raise OAuthTokenError("TikTok OAuth callback timed out") from None

        return await self._manager.exchange_tiktok_authorization_code(
            self.credentials,
            code=code,
            redirect_uri=self.settings.tiktok_oauth_redirect_uri,
            code_verifier=request.code_verifier,
        )

    async def authorize_with_redirect_url(
        self,
        request: TikTokAuthorizationRequest,
        redirect_url: str,
    ) -> TikTokTokenRecord:
        """Exchange a code copied out of the browser's address bar.

        The redirect target is a Cloudflare quick tunnel, and quick tunnels are
        assigned a new hostname on every start. The registered URI is therefore
        dead most of the time, and re-registering it in TikTok's portal before
        each authorization is the only thing that makes the listening callback
        in authorize() work.

        None of that is needed. TikTok puts the code in the query string of the
        redirect, so the browser failing to load the page does not lose it - it
        is still in the address bar. Pasting that URL here reaches the same
        exchange with the same PKCE verifier, which is why this has to happen
        inside the process that issued the request rather than in a later run.

        The checks mirror _handle_callback exactly: same redirect target, same
        state comparison, same code bounds. A pasted URL is less trustworthy
        than a callback we received, not more.
        """

        code = self._authorization_code_from_redirect(
            redirect_url,
            expected_state=request.state,
            expected_redirect=self.settings.tiktok_oauth_redirect_uri,
        )
        return await self._manager.exchange_tiktok_authorization_code(
            self.credentials,
            code=code,
            redirect_uri=self.settings.tiktok_oauth_redirect_uri,
            code_verifier=request.code_verifier,
        )

    @staticmethod
    def _authorization_code_from_redirect(
        redirect_url: str,
        *,
        expected_state: str,
        expected_redirect: str,
    ) -> str:
        parsed = urlsplit(redirect_url.strip())
        expected = urlsplit(expected_redirect)
        if (parsed.scheme, parsed.hostname, parsed.path) != (
            expected.scheme,
            expected.hostname,
            expected.path,
        ):
            raise OAuthTokenError(
                "the pasted URL is not this app's redirect target "
                f"({expected_redirect}); paste the address the browser landed on"
            )
        try:
            query = parse_qs(
                parsed.query,
                keep_blank_values=True,
                strict_parsing=True,
                max_num_fields=8,
            )
            returned_state = _single_query_value(query, "state")
        except ValueError:
            raise OAuthTokenError(
                "the pasted redirect URL has no readable state; copy the whole "
                "address including everything after the '?'"
            ) from None
        if not hmac.compare_digest(returned_state, expected_state):
            raise OAuthTokenError("the OAuth state did not match the issued request")
        if "error" in query:
            raise OAuthTokenError("TikTok authorization was declined")
        try:
            code = _single_query_value(query, "code")
        except ValueError:
            raise OAuthTokenError(
                "the pasted redirect URL did not carry an authorization code"
            ) from None
        if not code or len(code) > _MAX_AUTHORIZATION_CODE_LENGTH:
            raise OAuthTokenError("the pasted authorization code is empty or too long")
        return code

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
                        OAuthTokenError("TikTok authorization was declined")
                    )
                body = "TikTok authorization was declined. You can close this tab."
            else:
                code = _single_query_value(query, "code")
                if not code or len(code) > _MAX_AUTHORIZATION_CODE_LENGTH:
                    raise ValueError("invalid authorization code")
                if not callback_future.done():
                    callback_future.set_result(code)
                status = "200 OK"
                body = "Authorization received. You can close this tab."
        except (
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
            TimeoutError,
            UnicodeDecodeError,
            ValueError,
        ):
            pass
        finally:
            encoded = body.encode("utf-8")
            response = (
                f"HTTP/1.1 {status}\r\n"
                "Content-Type: text/plain; charset=utf-8\r\n"
                f"Content-Length: {len(encoded)}\r\n"
                "Cache-Control: no-store\r\n"
                "Connection: close\r\n\r\n"
            ).encode("ascii") + encoded
            writer.write(response)
            try:
                await writer.drain()
            except (ConnectionError, OSError):
                pass
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass


def _validate_scopes(scopes: Sequence[str]) -> tuple[str, ...]:
    normalized = tuple(dict.fromkeys(scope.strip().casefold() for scope in scopes))
    if (
        not normalized
        or len(normalized) > 8
        or any(not _SCOPE_PATTERN.fullmatch(scope) for scope in normalized)
        or "video.publish" not in normalized
    ):
        raise ValueError("TikTok OAuth scopes must include valid video.publish access")
    return normalized


def _single_query_value(query: dict[str, list[str]], key: str) -> str:
    values = query.get(key)
    if values is None or len(values) != 1:
        raise ValueError(f"callback query must contain one {key}")
    return values[0]


__all__ = [
    "DEFAULT_TIKTOK_OAUTH_SCOPES",
    "TIKTOK_AUTHORIZE_URL",
    "TikTokAuthorizationRequest",
    "TikTokDesktopOAuthService",
]
