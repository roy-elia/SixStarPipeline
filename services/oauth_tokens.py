"""Secure, refreshable OAuth token storage for publishing providers."""

from __future__ import annotations

import asyncio
import fcntl
import json
import math
import os
import re
import stat
from collections.abc import Callable, Mapping
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, AsyncIterator, ClassVar, Iterator, Literal, TypeAlias, cast
from uuid import uuid4

import httpx
from pydantic import SecretStr
from tenacity import AsyncRetrying, retry_if_exception, stop_after_attempt, wait_exponential


Provider: TypeAlias = Literal["youtube", "tiktok"]
MAX_TOKEN_FILE_BYTES = 64 * 1024
DEFAULT_TOKEN_LIFETIME = timedelta(hours=1)
DEFAULT_EXPIRY_SKEW = timedelta(minutes=5)
YOUTUBE_TOKEN_URL = "https://oauth2.googleapis.com/token"
TIKTOK_TOKEN_URL = "https://open.tiktokapis.com/v2/oauth/token/"
_SAFE_OAUTH_ERROR_CODES = frozenset(
    {
        "invalid_client",
        "invalid_grant",
        "invalid_request",
        "invalid_scope",
        "unauthorized_client",
        "unsupported_grant_type",
    }
)


class OAuthTokenError(RuntimeError):
    """Base class for errors that never include token or credential values."""


class TokenStorageError(OAuthTokenError):
    """Raised when private token storage fails validation or serialization."""


class OAuthRefreshError(OAuthTokenError):
    """Raised when an OAuth token cannot be refreshed safely."""

    def __init__(self, message: str, *, reason_code: str | None = None) -> None:
        super().__init__(message)
        self.reason_code = (
            reason_code if reason_code in _SAFE_OAUTH_ERROR_CODES else None
        )


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("OAuth token timestamps must include a timezone")
    return value.astimezone(timezone.utc)


def _require_secret(value: str, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must not be empty")
    return value


def _validated_authorization_revision(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or re.fullmatch(r"[a-f0-9]{32}", value) is None:
        raise ValueError("authorization revision must be a UUID hex value")
    return value


def _settings_secret(settings: Any, name: str) -> str | None:
    """Read one credential off settings, unwrapping SecretStr at the point of use.

    Returns None for a blank value because bool(SecretStr("")) is True, which
    would otherwise let an empty client secret pass the completeness check.
    """

    value = getattr(settings, name, None)
    if isinstance(value, SecretStr):
        value = value.get_secret_value()
    if not isinstance(value, str) or not value.strip():
        return None
    return value


@dataclass(frozen=True, slots=True)
class YouTubeTokenRecord:
    """Persisted YouTube OAuth token pair and expiry metadata."""

    provider: ClassVar[Literal["youtube"]] = "youtube"
    access_token: str = field(repr=False)
    refresh_token: str | None = field(default=None, repr=False)
    expires_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    token_type: str = "Bearer"
    scopes: tuple[str, ...] = ()
    authorization_revision: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "access_token", _require_secret(self.access_token, "access token"))
        if self.refresh_token is not None:
            object.__setattr__(
                self,
                "refresh_token",
                _require_secret(self.refresh_token, "refresh token"),
            )
        object.__setattr__(self, "expires_at", _utc(self.expires_at))
        object.__setattr__(self, "token_type", _require_secret(self.token_type, "token type"))
        object.__setattr__(self, "scopes", _validated_scopes(self.scopes))
        object.__setattr__(
            self,
            "authorization_revision",
            _validated_authorization_revision(self.authorization_revision),
        )

    def is_expiring(self, now: datetime, skew: timedelta = DEFAULT_EXPIRY_SKEW) -> bool:
        """Return whether this token should be refreshed before its next use."""

        return self.expires_at <= _utc(now) + skew


@dataclass(frozen=True, slots=True)
class TikTokTokenRecord:
    """Persisted TikTok OAuth token pair and expiry metadata."""

    provider: ClassVar[Literal["tiktok"]] = "tiktok"
    access_token: str = field(repr=False)
    refresh_token: str | None = field(default=None, repr=False)
    expires_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    refresh_expires_at: datetime | None = None
    token_type: str = "Bearer"
    scopes: tuple[str, ...] = ()
    open_id: str | None = None
    authorization_revision: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "access_token", _require_secret(self.access_token, "access token"))
        if self.refresh_token is not None:
            object.__setattr__(
                self,
                "refresh_token",
                _require_secret(self.refresh_token, "refresh token"),
            )
        object.__setattr__(self, "expires_at", _utc(self.expires_at))
        if self.refresh_expires_at is not None:
            object.__setattr__(
                self,
                "refresh_expires_at",
                _utc(self.refresh_expires_at),
            )
        object.__setattr__(self, "token_type", _require_secret(self.token_type, "token type"))
        object.__setattr__(self, "scopes", _validated_scopes(self.scopes))
        object.__setattr__(
            self,
            "authorization_revision",
            _validated_authorization_revision(self.authorization_revision),
        )
        if self.open_id is not None and not isinstance(self.open_id, str):
            raise ValueError("TikTok open id must be a string")

    def is_expiring(self, now: datetime, skew: timedelta = DEFAULT_EXPIRY_SKEW) -> bool:
        """Return whether this token should be refreshed before its next use."""

        return self.expires_at <= _utc(now) + skew


TokenRecord: TypeAlias = YouTubeTokenRecord | TikTokTokenRecord


@dataclass(frozen=True, slots=True)
class YouTubeOAuthCredentials:
    """Confidential YouTube OAuth client configuration."""

    client_id: str = field(repr=False)
    client_secret: str = field(repr=False)
    token_url: str = YOUTUBE_TOKEN_URL

    def __post_init__(self) -> None:
        _require_secret(self.client_id, "YouTube client id")
        _require_secret(self.client_secret, "YouTube client secret")
        _validate_https_url(self.token_url, "YouTube token URL")

    @classmethod
    def from_environment(
        cls,
        environ: Mapping[str, str] | None = None,
    ) -> "YouTubeOAuthCredentials":
        """Load credentials from environment values without emitting their contents."""

        values = os.environ if environ is None else environ
        try:
            client_id = values["YOUTUBE_CLIENT_ID"]
            client_secret = values["YOUTUBE_CLIENT_SECRET"]
        except KeyError:
            raise OAuthTokenError("YouTube OAuth client environment is incomplete") from None
        return cls(
            client_id=client_id,
            client_secret=client_secret,
            token_url=values.get("YOUTUBE_TOKEN_URL", YOUTUBE_TOKEN_URL),
        )

    @classmethod
    def from_settings(cls, settings: Any) -> "YouTubeOAuthCredentials":
        """Load credentials parsed by pydantic-settings without exposing them."""

        client_id = getattr(settings, "youtube_client_id", None)
        client_secret = _settings_secret(settings, "youtube_client_secret")
        if not client_id or not client_secret:
            raise OAuthTokenError("YouTube OAuth client configuration is incomplete")
        return cls(
            client_id=client_id,
            client_secret=client_secret,
            token_url=getattr(settings, "youtube_token_url", YOUTUBE_TOKEN_URL),
        )


@dataclass(frozen=True, slots=True)
class TikTokOAuthCredentials:
    """Confidential TikTok OAuth client configuration."""

    client_key: str = field(repr=False)
    client_secret: str = field(repr=False)
    token_url: str = TIKTOK_TOKEN_URL

    def __post_init__(self) -> None:
        _require_secret(self.client_key, "TikTok client key")
        _require_secret(self.client_secret, "TikTok client secret")
        _validate_https_url(self.token_url, "TikTok token URL")

    @classmethod
    def from_environment(
        cls,
        environ: Mapping[str, str] | None = None,
    ) -> "TikTokOAuthCredentials":
        """Load credentials from environment values without emitting their contents."""

        values = os.environ if environ is None else environ
        try:
            client_key = values["TIKTOK_CLIENT_KEY"]
            client_secret = values["TIKTOK_CLIENT_SECRET"]
        except KeyError:
            raise OAuthTokenError("TikTok OAuth client environment is incomplete") from None
        return cls(
            client_key=client_key,
            client_secret=client_secret,
            token_url=values.get("TIKTOK_TOKEN_URL", TIKTOK_TOKEN_URL),
        )

    @classmethod
    def from_settings(cls, settings: Any) -> "TikTokOAuthCredentials":
        """Load credentials parsed by pydantic-settings from the local env file."""

        client_key = getattr(settings, "tiktok_client_key", None)
        client_secret = _settings_secret(settings, "tiktok_client_secret")
        if not client_key or not client_secret:
            raise OAuthTokenError("TikTok OAuth client configuration is incomplete")
        return cls(client_key=client_key, client_secret=client_secret)


OAuthCredentials: TypeAlias = YouTubeOAuthCredentials | TikTokOAuthCredentials


def _validate_https_url(url: str, label: str) -> None:
    try:
        parsed = httpx.URL(url)
    except (TypeError, ValueError):
        raise ValueError(f"{label} is invalid") from None
    if parsed.scheme != "https" or not parsed.host or parsed.username or parsed.password:
        raise ValueError(f"{label} must be an HTTPS URL without user information")


class OAuthTokenStore:
    """Atomic JSON token storage constrained to a private, owned directory."""

    def __init__(self, path: str | Path) -> None:
        self.path = _prepare_storage_path(Path(path))
        self._parent = self.path.parent
        self._lock_name = f".{self.path.name}.lock"

    def load(self, provider: Provider) -> TokenRecord | None:
        """Load and validate one provider record from disk."""

        payload = self._read_payload()
        raw_record = payload.get(provider)
        if raw_record is None:
            return None
        if not isinstance(raw_record, dict):
            raise TokenStorageError("OAuth token storage contains an invalid record")
        try:
            return _record_from_json(provider, raw_record)
        except (KeyError, TypeError, ValueError, OverflowError):
            raise TokenStorageError("OAuth token storage contains an invalid record") from None

    def save(self, record: TokenRecord) -> None:
        """Atomically save a record while preserving the other provider's record."""

        with self._synchronous_lock():
            self._save_locked(record)

    def delete(self, provider: Provider) -> bool:
        """Atomically remove one provider record while preserving every other one."""

        with self._synchronous_lock():
            payload = self._read_payload()
            if provider not in payload:
                return False
            del payload[provider]
            encoded = (
                json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n"
            ).encode("utf-8")
            directory_fd = self._open_parent_fd()
            temp_name = f".{self.path.name}.{uuid4().hex}.tmp"
            fd: int | None = None
            try:
                self._validate_existing_target(directory_fd)
                fd = os.open(
                    temp_name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=directory_fd,
                )
                _write_all(fd, encoded)
                os.fsync(fd)
                os.close(fd)
                fd = None
                os.replace(
                    temp_name,
                    self.path.name,
                    src_dir_fd=directory_fd,
                    dst_dir_fd=directory_fd,
                )
                os.fsync(directory_fd)
            except OSError:
                raise TokenStorageError(
                    "OAuth token record could not be deleted safely"
                ) from None
            finally:
                if fd is not None:
                    os.close(fd)
                try:
                    os.unlink(temp_name, dir_fd=directory_fd)
                except FileNotFoundError:
                    pass
                finally:
                    os.close(directory_fd)
            return True

    def _save_bootstrap(self, record: TokenRecord, *, overwrite: bool) -> bool:
        with self._synchronous_lock():
            if self.load(record.provider) is not None and not overwrite:
                return False
            self._save_locked(record)
            return True

    @asynccontextmanager
    async def refresh_lock(self) -> AsyncIterator[None]:
        """Hold a cross-process advisory lock for a load-refresh-save transaction."""

        fd = self._open_lock_file()
        acquired = False
        try:
            while not acquired:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                except BlockingIOError:
                    await asyncio.sleep(0.025)
            yield
        finally:
            if acquired:
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    @contextmanager
    def _synchronous_lock(self) -> Iterator[None]:
        fd = self._open_lock_file()
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _open_lock_file(self) -> int:
        directory_fd = self._open_parent_fd()
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
        try:
            fd = os.open(self._lock_name, flags, 0o600, dir_fd=directory_fd)
        except OSError:
            raise TokenStorageError("OAuth token lock file is unsafe") from None
        finally:
            os.close(directory_fd)
        try:
            _validate_private_file_fd(fd, "OAuth token lock file")
        except Exception:
            os.close(fd)
            raise
        return fd

    def _read_payload(self) -> dict[str, Any]:
        directory_fd = self._open_parent_fd()
        try:
            try:
                fd = os.open(
                    self.path.name,
                    os.O_RDONLY | os.O_NOFOLLOW,
                    dir_fd=directory_fd,
                )
            except FileNotFoundError:
                return {}
            except OSError:
                raise TokenStorageError("OAuth token file is unsafe") from None
            try:
                metadata = _validate_private_file_fd(fd, "OAuth token file")
                if metadata.st_size > MAX_TOKEN_FILE_BYTES:
                    raise TokenStorageError("OAuth token file exceeds the size limit")
                raw = _read_all(fd, MAX_TOKEN_FILE_BYTES + 1)
            finally:
                os.close(fd)
        finally:
            os.close(directory_fd)

        if len(raw) > MAX_TOKEN_FILE_BYTES:
            raise TokenStorageError("OAuth token file exceeds the size limit")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise TokenStorageError("OAuth token file is not valid JSON") from None
        if not isinstance(payload, dict) or not set(payload).issubset({"youtube", "tiktok"}):
            raise TokenStorageError("OAuth token file has an invalid structure")
        return cast(dict[str, Any], payload)

    def _save_locked(self, record: TokenRecord) -> None:
        payload = self._read_payload()
        payload[record.provider] = _record_to_json(record)
        encoded = (json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n").encode(
            "utf-8"
        )
        if len(encoded) > MAX_TOKEN_FILE_BYTES:
            raise TokenStorageError("OAuth token data exceeds the size limit")

        directory_fd = self._open_parent_fd()
        temp_name = f".{self.path.name}.{uuid4().hex}.tmp"
        fd: int | None = None
        try:
            self._validate_existing_target(directory_fd)
            fd = os.open(
                temp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=directory_fd,
            )
            _write_all(fd, encoded)
            os.fsync(fd)
            os.close(fd)
            fd = None
            self._validate_existing_target(directory_fd)
            os.replace(
                temp_name,
                self.path.name,
                src_dir_fd=directory_fd,
                dst_dir_fd=directory_fd,
            )
            os.fsync(directory_fd)
        except TokenStorageError:
            raise
        except OSError:
            raise TokenStorageError("OAuth token file could not be written safely") from None
        finally:
            if fd is not None:
                os.close(fd)
            try:
                os.unlink(temp_name, dir_fd=directory_fd)
            except FileNotFoundError:
                pass
            finally:
                os.close(directory_fd)

    def _validate_existing_target(self, directory_fd: int) -> None:
        try:
            metadata = os.stat(self.path.name, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        _validate_private_metadata(metadata, "OAuth token file")

    def _validate_parent(self) -> None:
        try:
            metadata = self._parent.stat(follow_symlinks=False)
        except (FileNotFoundError, OSError):
            raise TokenStorageError("OAuth token directory is unavailable") from None
        if stat.S_ISLNK(metadata.st_mode):
            raise TokenStorageError("OAuth token directory must not be a symlink")
        if not stat.S_ISDIR(metadata.st_mode):
            raise TokenStorageError("OAuth token parent must be a directory")
        if metadata.st_uid != os.getuid():
            raise PermissionError("OAuth token directory must be owned by the current user")
        if stat.S_IMODE(metadata.st_mode) != 0o700:
            raise PermissionError("OAuth token directory permissions must be 0700")

    def _open_parent_fd(self) -> int:
        self._validate_parent()
        try:
            fd = os.open(
                self._parent,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            )
        except OSError:
            raise TokenStorageError("OAuth token directory is unsafe") from None
        try:
            metadata = os.fstat(fd)
            if not stat.S_ISDIR(metadata.st_mode):
                raise TokenStorageError("OAuth token parent must be a directory")
            if metadata.st_uid != os.getuid():
                raise PermissionError(
                    "OAuth token directory must be owned by the current user"
                )
            if stat.S_IMODE(metadata.st_mode) != 0o700:
                raise PermissionError("OAuth token directory permissions must be 0700")
        except Exception:
            os.close(fd)
            raise
        return fd


class _TransientOAuthError(Exception):
    """Internal marker used solely for tenacity retry selection."""


def _is_transient_refresh_failure(exc: BaseException) -> bool:
    return isinstance(exc, (httpx.TransportError, _TransientOAuthError))


class OAuthTokenManager:
    """Return fresh provider tokens while preventing local refresh storms."""

    def __init__(
        self,
        store: OAuthTokenStore,
        *,
        client: httpx.AsyncClient | None = None,
        expiry_skew: timedelta = DEFAULT_EXPIRY_SKEW,
        max_refresh_attempts: int = 3,
        retry_wait_seconds: float = 1.0,
        timeout: float = 20.0,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if expiry_skew < timedelta(0):
            raise ValueError("expiry skew must not be negative")
        if max_refresh_attempts < 1:
            raise ValueError("max refresh attempts must be positive")
        if retry_wait_seconds < 0:
            raise ValueError("retry wait must not be negative")
        self.store = store
        self.expiry_skew = expiry_skew
        self.max_refresh_attempts = max_refresh_attempts
        self.retry_wait_seconds = retry_wait_seconds
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._client = client or httpx.AsyncClient(timeout=timeout)
        self._owns_client = client is None
        self._locks: dict[Provider, asyncio.Lock] = {
            "youtube": asyncio.Lock(),
            "tiktok": asyncio.Lock(),
        }

    async def __aenter__(self) -> "OAuthTokenManager":
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the internally created HTTP client."""

        if self._owns_client:
            await self._client.aclose()

    async def get_youtube_token(
        self,
        credentials: YouTubeOAuthCredentials,
    ) -> YouTubeTokenRecord:
        """Return a usable YouTube token, refreshing and persisting when needed."""

        record = await self._get_valid_token("youtube", credentials)
        return cast(YouTubeTokenRecord, record)

    async def get_tiktok_token(
        self,
        credentials: TikTokOAuthCredentials,
    ) -> TikTokTokenRecord:
        """Return a usable TikTok token, refreshing and persisting when needed."""

        record = await self._get_valid_token("tiktok", credentials)
        return cast(TikTokTokenRecord, record)

    async def exchange_tiktok_authorization_code(
        self,
        credentials: TikTokOAuthCredentials,
        *,
        code: str,
        redirect_uri: str,
        code_verifier: str,
    ) -> TikTokTokenRecord:
        """Exchange one desktop PKCE code and persist the refreshable token pair."""

        _require_secret(code, "TikTok authorization code")
        _require_secret(redirect_uri, "TikTok redirect URI")
        _require_secret(code_verifier, "TikTok PKCE verifier")
        payload: dict[str, Any] | None = None
        try:
            async for attempt in self._transient_retrying():
                with attempt:
                    response = await self._client.post(
                        credentials.token_url,
                        data={
                            "client_key": credentials.client_key,
                            "client_secret": credentials.client_secret,
                            "code": code,
                            "grant_type": "authorization_code",
                            "redirect_uri": redirect_uri,
                            "code_verifier": code_verifier,
                        },
                        headers={
                            "Content-Type": "application/x-www-form-urlencoded",
                            "Cache-Control": "no-cache",
                        },
                    )
                    payload = _response_payload(response, "tiktok")
        except (httpx.TransportError, _TransientOAuthError):
            raise OAuthTokenError(
                "TikTok OAuth code exchange failed after transient errors"
            ) from None
        if payload is None:
            raise OAuthTokenError("TikTok OAuth code exchange failed")
        if isinstance(payload.get("data"), dict):
            payload = cast(dict[str, Any], payload["data"])
        now = self._now()
        refresh_lifetime = _response_lifetime(
            payload,
            "refresh_expires_in",
            "tiktok",
        )
        record = TikTokTokenRecord(
            access_token=_required_response_secret(payload, "access_token", "tiktok"),
            refresh_token=_required_response_secret(payload, "refresh_token", "tiktok"),
            expires_at=now + _response_lifetime(payload, "expires_in", "tiktok"),
            refresh_expires_at=now + refresh_lifetime,
            token_type=_optional_string(payload, "token_type") or "Bearer",
            scopes=_response_scopes(payload, ()),
            open_id=_optional_string(payload, "open_id"),
            authorization_revision=uuid4().hex,
        )
        if "video.publish" not in {scope.casefold() for scope in record.scopes}:
            raise OAuthTokenError(
                "TikTok authorization did not grant the video.publish scope"
            )
        self.store.save(record)
        return record

    async def exchange_youtube_authorization_code(
        self,
        credentials: YouTubeOAuthCredentials,
        *,
        code: str,
        redirect_uri: str,
        code_verifier: str,
        scopes: tuple[str, ...],
    ) -> YouTubeTokenRecord:
        """Exchange one desktop PKCE code and persist a refreshable token pair."""

        _require_secret(code, "YouTube authorization code")
        _require_secret(redirect_uri, "YouTube redirect URI")
        _require_secret(code_verifier, "YouTube PKCE verifier")
        if not scopes:
            raise OAuthTokenError("YouTube authorization scopes must not be empty")

        payload: dict[str, Any] | None = None
        try:
            async for attempt in self._transient_retrying():
                with attempt:
                    response = await self._client.post(
                        credentials.token_url,
                        data={
                            "client_id": credentials.client_id,
                            "client_secret": credentials.client_secret,
                            "code": code,
                            "grant_type": "authorization_code",
                            "redirect_uri": redirect_uri,
                            "code_verifier": code_verifier,
                        },
                        headers={
                            "Content-Type": "application/x-www-form-urlencoded",
                            "Cache-Control": "no-cache",
                        },
                    )
                    payload = _response_payload(response, "youtube")
        except (httpx.TransportError, _TransientOAuthError):
            raise OAuthTokenError(
                "YouTube OAuth code exchange failed after transient errors"
            ) from None

        if payload is None:
            raise OAuthTokenError("YouTube OAuth code exchange failed")

        requested_scopes = tuple(scope.strip() for scope in scopes if scope.strip())
        granted_scopes = _response_scopes(payload, requested_scopes)
        granted_scope_set = {scope.casefold() for scope in granted_scopes}
        if not all(scope.casefold() in granted_scope_set for scope in requested_scopes):
            raise OAuthTokenError("YouTube authorization did not grant the requested scopes")

        now = self._now()
        record = YouTubeTokenRecord(
            access_token=_required_response_secret(payload, "access_token", "youtube"),
            refresh_token=_required_response_secret(payload, "refresh_token", "youtube"),
            expires_at=now + _response_lifetime(payload, "expires_in", "youtube"),
            token_type=_optional_string(payload, "token_type") or "Bearer",
            scopes=granted_scopes,
            authorization_revision=uuid4().hex,
        )
        self.store.save(record)
        return record

    async def get_youtube_access_token(self, credentials: YouTubeOAuthCredentials) -> str:
        return (await self.get_youtube_token(credentials)).access_token

    async def get_tiktok_access_token(self, credentials: TikTokOAuthCredentials) -> str:
        return (await self.get_tiktok_token(credentials)).access_token

    async def _get_valid_token(
        self,
        provider: Provider,
        credentials: OAuthCredentials,
    ) -> TokenRecord:
        record = self.store.load(provider)
        if record is None:
            raise OAuthRefreshError(f"{provider} OAuth token is not configured")
        if not record.is_expiring(self._now(), self.expiry_skew):
            return record

        async with self._locks[provider]:
            async with self.store.refresh_lock():
                record = self.store.load(provider)
                if record is None:
                    raise OAuthRefreshError(f"{provider} OAuth token is not configured")
                if not record.is_expiring(self._now(), self.expiry_skew):
                    return record
                if not record.refresh_token:
                    raise OAuthRefreshError(f"{provider} OAuth refresh token is not configured")
                if (
                    isinstance(record, TikTokTokenRecord)
                    and record.refresh_expires_at is not None
                    and record.refresh_expires_at <= self._now() + self.expiry_skew
                ):
                    raise OAuthRefreshError("tiktok OAuth refresh token has expired")
                refreshed = await self._refresh(provider, record, credentials)
                self.store._save_locked(refreshed)
                return refreshed

    async def _refresh(
        self,
        provider: Provider,
        record: TokenRecord,
        credentials: OAuthCredentials,
    ) -> TokenRecord:
        retrying = self._transient_retrying()
        try:
            async for attempt in retrying:
                with attempt:
                    if provider == "youtube":
                        if not isinstance(record, YouTubeTokenRecord) or not isinstance(
                            credentials, YouTubeOAuthCredentials
                        ):
                            raise OAuthRefreshError("YouTube OAuth configuration is invalid")
                        return await self._refresh_youtube(record, credentials)
                    if not isinstance(record, TikTokTokenRecord) or not isinstance(
                        credentials, TikTokOAuthCredentials
                    ):
                        raise OAuthRefreshError("TikTok OAuth configuration is invalid")
                    return await self._refresh_tiktok(record, credentials)
        except OAuthRefreshError:
            raise
        except (httpx.TransportError, _TransientOAuthError):
            raise OAuthRefreshError(
                f"{provider} OAuth refresh failed after transient errors"
            ) from None
        raise OAuthRefreshError(f"{provider} OAuth refresh failed")

    def _transient_retrying(self) -> AsyncRetrying:
        """Build the bounded retry policy shared by token endpoint calls."""

        return AsyncRetrying(
            retry=retry_if_exception(_is_transient_refresh_failure),
            stop=stop_after_attempt(self.max_refresh_attempts),
            wait=wait_exponential(
                multiplier=self.retry_wait_seconds,
                min=self.retry_wait_seconds,
                max=max(self.retry_wait_seconds, 30.0),
            ),
            reraise=True,
        )

    async def _refresh_youtube(
        self,
        record: YouTubeTokenRecord,
        credentials: YouTubeOAuthCredentials,
    ) -> YouTubeTokenRecord:
        response = await self._client.post(
            credentials.token_url,
            data={
                "client_id": credentials.client_id,
                "client_secret": credentials.client_secret,
                "grant_type": "refresh_token",
                "refresh_token": record.refresh_token,
            },
        )
        payload = _response_payload(response, "youtube")
        now = self._now()
        return YouTubeTokenRecord(
            access_token=_required_response_secret(payload, "access_token", "youtube"),
            refresh_token=_rotated_refresh_token(payload, record.refresh_token),
            expires_at=now + _response_lifetime(payload, "expires_in", "youtube"),
            token_type=_optional_string(payload, "token_type") or record.token_type,
            scopes=_response_scopes(payload, record.scopes),
            authorization_revision=record.authorization_revision or uuid4().hex,
        )

    async def _refresh_tiktok(
        self,
        record: TikTokTokenRecord,
        credentials: TikTokOAuthCredentials,
    ) -> TikTokTokenRecord:
        response = await self._client.post(
            credentials.token_url,
            data={
                "client_key": credentials.client_key,
                "client_secret": credentials.client_secret,
                "grant_type": "refresh_token",
                "refresh_token": record.refresh_token,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        payload = _response_payload(response, "tiktok")
        if isinstance(payload.get("data"), dict):
            payload = cast(dict[str, Any], payload["data"])
        now = self._now()
        refresh_lifetime = _optional_response_lifetime(
            payload,
            "refresh_expires_in",
            "tiktok",
        )
        return TikTokTokenRecord(
            access_token=_required_response_secret(payload, "access_token", "tiktok"),
            refresh_token=_rotated_refresh_token(payload, record.refresh_token),
            expires_at=now + _response_lifetime(payload, "expires_in", "tiktok"),
            refresh_expires_at=(
                now + refresh_lifetime
                if refresh_lifetime is not None
                else record.refresh_expires_at
            ),
            token_type=_optional_string(payload, "token_type") or record.token_type,
            scopes=_response_scopes(payload, record.scopes),
            open_id=_optional_string(payload, "open_id") or record.open_id,
            authorization_revision=record.authorization_revision or uuid4().hex,
        )

    def _now(self) -> datetime:
        try:
            return _utc(self._clock())
        except (TypeError, ValueError):
            raise OAuthTokenError("OAuth clock returned an invalid timestamp") from None


def bootstrap_tokens_from_environment(
    store: OAuthTokenStore,
    environ: Mapping[str, str] | None = None,
    *,
    now: datetime | None = None,
    overwrite: bool = False,
) -> tuple[Provider, ...]:
    """Persist provider tokens found in the environment without logging values."""

    values = os.environ if environ is None else environ
    current_time = _utc(now or datetime.now(timezone.utc))
    bootstrapped: list[Provider] = []
    for provider in ("youtube", "tiktok"):
        typed_provider = cast(Provider, provider)
        prefix = provider.upper()
        access_token = values.get(f"{prefix}_ACCESS_TOKEN")
        if not access_token:
            continue
        try:
            expires_at = _environment_expiry(values, prefix, current_time)
            scopes = tuple(values.get(f"{prefix}_SCOPES", "").split())
            common: dict[str, Any] = {
                "access_token": access_token,
                "refresh_token": values.get(f"{prefix}_REFRESH_TOKEN") or None,
                "expires_at": expires_at,
                "token_type": values.get(f"{prefix}_TOKEN_TYPE", "Bearer"),
                "scopes": scopes,
                "authorization_revision": uuid4().hex,
            }
            if typed_provider == "youtube":
                record: TokenRecord = YouTubeTokenRecord(**common)
            else:
                record = TikTokTokenRecord(
                    **common,
                    refresh_expires_at=_optional_environment_expiry(
                        values,
                        prefix,
                        "REFRESH_EXPIRES",
                        current_time,
                    ),
                    open_id=values.get("TIKTOK_OPEN_ID") or None,
                )
        except (TypeError, ValueError):
            raise OAuthTokenError(
                f"{provider} OAuth token environment is invalid"
            ) from None
        if store._save_bootstrap(record, overwrite=overwrite):
            bootstrapped.append(typed_provider)
    return tuple(bootstrapped)


def _prepare_storage_path(path: Path) -> Path:
    expanded = path.expanduser()
    if not expanded.name or expanded.name in {".", ".."}:
        raise TokenStorageError("OAuth token path must name a file")
    if ".." in expanded.parts:
        raise TokenStorageError("OAuth token path must not contain parent traversal")
    absolute = expanded if expanded.is_absolute() else Path.cwd() / expanded
    _reject_symlink_components(absolute.parent)

    parent_existed = absolute.parent.exists()
    try:
        absolute.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    except OSError:
        raise TokenStorageError("OAuth token directory could not be created") from None
    _reject_symlink_components(absolute.parent)
    if not parent_existed:
        try:
            absolute.parent.chmod(0o700)
        except OSError:
            raise TokenStorageError("OAuth token directory could not be secured") from None

    parent_metadata = absolute.parent.stat(follow_symlinks=False)
    if not stat.S_ISDIR(parent_metadata.st_mode):
        raise TokenStorageError("OAuth token parent must be a directory")
    if parent_metadata.st_uid != os.getuid():
        raise PermissionError("OAuth token directory must be owned by the current user")
    if stat.S_IMODE(parent_metadata.st_mode) != 0o700:
        raise PermissionError("OAuth token directory permissions must be 0700")
    if absolute.exists() or absolute.is_symlink():
        metadata = absolute.lstat()
        _validate_private_metadata(metadata, "OAuth token file")
    return absolute


def _reject_symlink_components(path: Path) -> None:
    current = Path(path.anchor)
    for part in path.parts[1:] if path.is_absolute() else path.parts:
        current /= part
        try:
            metadata = current.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            raise TokenStorageError("OAuth token path could not be validated") from None
        if stat.S_ISLNK(metadata.st_mode):
            raise TokenStorageError("OAuth token path must not contain symlinks")


def _validate_private_metadata(metadata: os.stat_result, label: str) -> None:
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise TokenStorageError(f"{label} must be a regular file")
    if metadata.st_uid != os.getuid():
        raise PermissionError(f"{label} must be owned by the current user")
    if stat.S_IMODE(metadata.st_mode) != 0o600:
        raise PermissionError(f"{label} permissions must be 0600")


def _validate_private_file_fd(fd: int, label: str) -> os.stat_result:
    metadata = os.fstat(fd)
    _validate_private_metadata(metadata, label)
    return metadata


def _validated_scopes(scopes: tuple[str, ...]) -> tuple[str, ...]:
    if isinstance(scopes, str):
        raise ValueError("OAuth scopes must be a sequence of strings")
    values = tuple(scopes)
    if not all(isinstance(scope, str) and scope for scope in values):
        raise ValueError("OAuth scopes must be non-empty strings")
    return values


def _read_all(fd: int, limit: int) -> bytes:
    chunks: list[bytes] = []
    remaining = limit
    while remaining:
        chunk = os.read(fd, min(remaining, 16 * 1024))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _write_all(fd: int, payload: bytes) -> None:
    view = memoryview(payload)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short token file write")
        view = view[written:]


def _record_to_json(record: TokenRecord) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "access_token": record.access_token,
        "refresh_token": record.refresh_token,
        "expires_at": record.expires_at.timestamp(),
        "token_type": record.token_type,
        "scopes": list(record.scopes),
        "authorization_revision": record.authorization_revision,
    }
    if isinstance(record, TikTokTokenRecord):
        payload["refresh_expires_at"] = (
            record.refresh_expires_at.timestamp()
            if record.refresh_expires_at is not None
            else None
        )
        payload["open_id"] = record.open_id
    return payload


def _record_from_json(provider: Provider, payload: dict[str, Any]) -> TokenRecord:
    allowed = {
        "access_token",
        "refresh_token",
        "expires_at",
        "token_type",
        "scopes",
        "authorization_revision",
    }
    if provider == "tiktok":
        allowed |= {"refresh_expires_at", "open_id"}
    if not set(payload).issubset(allowed):
        raise ValueError("unexpected token field")
    scopes = payload.get("scopes", [])
    if not isinstance(scopes, list) or not all(isinstance(scope, str) for scope in scopes):
        raise ValueError("invalid scopes")
    common: dict[str, Any] = {
        "access_token": payload["access_token"],
        "refresh_token": payload.get("refresh_token"),
        "expires_at": datetime.fromtimestamp(float(payload["expires_at"]), timezone.utc),
        "token_type": payload.get("token_type", "Bearer"),
        "scopes": tuple(scopes),
        "authorization_revision": payload.get("authorization_revision"),
    }
    if provider == "youtube":
        return YouTubeTokenRecord(**common)
    refresh_expires_at = payload.get("refresh_expires_at")
    return TikTokTokenRecord(
        **common,
        refresh_expires_at=(
            datetime.fromtimestamp(float(refresh_expires_at), timezone.utc)
            if refresh_expires_at is not None
            else None
        ),
        open_id=payload.get("open_id"),
    )


def _response_payload(response: httpx.Response, provider: Provider) -> dict[str, Any]:
    if response.status_code == 429 or 500 <= response.status_code <= 599:
        raise _TransientOAuthError(f"transient HTTP {response.status_code}")
    if response.status_code >= 400:
        reason_code = _safe_oauth_error_code(response)
        raise OAuthRefreshError(
            f"{provider} OAuth refresh was rejected (HTTP {response.status_code})",
            reason_code=reason_code,
        )
    try:
        payload = response.json()
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        raise OAuthRefreshError(f"{provider} OAuth response was invalid") from None
    if not isinstance(payload, dict):
        raise OAuthRefreshError(f"{provider} OAuth response was invalid")
    return cast(dict[str, Any], payload)


def _safe_oauth_error_code(response: httpx.Response) -> str | None:
    """Return only a fixed OAuth code, never provider prose or token material."""

    try:
        payload = response.json()
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    candidate = payload.get("error")
    if isinstance(candidate, dict):
        candidate = candidate.get("status") or candidate.get("code")
    if not isinstance(candidate, str):
        return None
    normalized = candidate.strip().casefold()
    return normalized if normalized in _SAFE_OAUTH_ERROR_CODES else None


def _required_response_secret(payload: dict[str, Any], key: str, provider: Provider) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value:
        raise OAuthRefreshError(f"{provider} OAuth response omitted required token data")
    return value


def _rotated_refresh_token(payload: dict[str, Any], existing: str | None) -> str | None:
    value = payload.get("refresh_token")
    return value if isinstance(value, str) and value else existing


def _response_lifetime(
    payload: dict[str, Any],
    key: str,
    provider: Provider,
) -> timedelta:
    lifetime = _optional_response_lifetime(payload, key, provider)
    if lifetime is None:
        raise OAuthRefreshError(f"{provider} OAuth response omitted expiry data")
    return lifetime


def _optional_response_lifetime(
    payload: dict[str, Any],
    key: str,
    provider: Provider,
) -> timedelta | None:
    value = payload.get(key)
    if value is None:
        return None
    if isinstance(value, bool):
        raise OAuthRefreshError(f"{provider} OAuth response contained invalid expiry data")
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        raise OAuthRefreshError(
            f"{provider} OAuth response contained invalid expiry data"
        ) from None
    if (
        not math.isfinite(seconds)
        or seconds <= 0
        or seconds > 10 * 365 * 24 * 60 * 60
    ):
        raise OAuthRefreshError(f"{provider} OAuth response contained invalid expiry data")
    return timedelta(seconds=seconds)


def _optional_string(payload: dict[str, Any], key: str) -> str | None:
    value = payload.get(key)
    return value if isinstance(value, str) and value else None


def _response_scopes(payload: dict[str, Any], existing: tuple[str, ...]) -> tuple[str, ...]:
    value = payload.get("scope")
    if isinstance(value, str):
        return tuple(value.replace(",", " ").split())
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return tuple(value)
    return existing


def _environment_expiry(
    environ: Mapping[str, str],
    prefix: str,
    now: datetime,
) -> datetime:
    exact = environ.get(f"{prefix}_TOKEN_EXPIRES_AT")
    relative = environ.get(f"{prefix}_TOKEN_EXPIRES_IN")
    if exact:
        return _parse_environment_timestamp(exact)
    if relative:
        return now + _parse_environment_lifetime(relative)
    return now + DEFAULT_TOKEN_LIFETIME


def _optional_environment_expiry(
    environ: Mapping[str, str],
    prefix: str,
    stem: str,
    now: datetime,
) -> datetime | None:
    exact = environ.get(f"{prefix}_{stem}_AT")
    relative = environ.get(f"{prefix}_{stem}_IN")
    if exact:
        return _parse_environment_timestamp(exact)
    if relative:
        return now + _parse_environment_lifetime(relative)
    return None


def _parse_environment_timestamp(value: str) -> datetime:
    try:
        return datetime.fromtimestamp(float(value), timezone.utc)
    except (ValueError, OverflowError):
        try:
            return _utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
        except (TypeError, ValueError, OverflowError):
            raise ValueError("invalid OAuth expiry timestamp") from None


def _parse_environment_lifetime(value: str) -> timedelta:
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("invalid OAuth expiry lifetime") from None
    if (
        not math.isfinite(seconds)
        or seconds <= 0
        or seconds > 10 * 365 * 24 * 60 * 60
    ):
        raise ValueError("invalid OAuth expiry lifetime")
    return timedelta(seconds=seconds)


class AccessTokenSource:
    """Adapt an OAuthTokenManager to a provider-specific async token getter."""

    def __init__(
        self,
        provider: Provider,
        manager: OAuthTokenManager,
        credentials: OAuthCredentials,
    ) -> None:
        self._provider = provider
        self._manager = manager
        self._credentials = credentials

    async def access_token(self) -> str:
        if self._provider == "youtube":
            return await self._manager.get_youtube_access_token(
                cast(YouTubeOAuthCredentials, self._credentials)
            )
        return await self._manager.get_tiktok_access_token(
            cast(TikTokOAuthCredentials, self._credentials)
        )

    async def aclose(self) -> None:
        # No-op when the httpx client is shared from the publisher
        # (manager._owns_client is False); closes it only when manager owns it.
        await self._manager.aclose()


def build_access_token_source(
    provider: Provider,
    settings: Any,
    *,
    client: httpx.AsyncClient | None = None,
    environ: Mapping[str, str] | None = None,
) -> "AccessTokenSource | None":
    """Build a refreshing token source, or None when OAuth refresh is disabled."""

    if not getattr(settings, "oauth_refresh_enabled", False):
        return None
    store = OAuthTokenStore(settings.oauth_token_store_path)
    record = store.load(provider)
    if record is None or not record.refresh_token:
        raise OAuthRefreshError(
            f"{provider} OAuth refresh is enabled but no bootstrapped refresh token exists"
        )
    if provider == "youtube":
        credentials = (
            YouTubeOAuthCredentials.from_settings(settings)
            if environ is None
            else YouTubeOAuthCredentials.from_environment(environ)
        )
    else:
        credentials = (
            TikTokOAuthCredentials.from_settings(settings)
            if environ is None
            else TikTokOAuthCredentials.from_environment(environ)
        )
    manager = OAuthTokenManager(
        store,
        client=client,
        expiry_skew=timedelta(seconds=settings.oauth_expiry_skew_seconds),
    )
    return AccessTokenSource(provider, manager, credentials)


__all__ = [
    "AccessTokenSource",
    "DEFAULT_EXPIRY_SKEW",
    "OAuthRefreshError",
    "OAuthTokenError",
    "OAuthTokenManager",
    "OAuthTokenStore",
    "TikTokOAuthCredentials",
    "TikTokTokenRecord",
    "TokenStorageError",
    "YouTubeOAuthCredentials",
    "YouTubeTokenRecord",
    "bootstrap_tokens_from_environment",
    "build_access_token_source",
]
