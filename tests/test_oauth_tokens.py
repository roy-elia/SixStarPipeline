"""Focused tests for secure OAuth token lifecycle primitives."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from services.oauth_tokens import (
    OAuthRefreshError,
    OAuthTokenError,
    OAuthTokenManager,
    OAuthTokenStore,
    TikTokOAuthCredentials,
    TikTokTokenRecord,
    TokenStorageError,
    YouTubeOAuthCredentials,
    YouTubeTokenRecord,
    bootstrap_tokens_from_environment,
)


NOW = datetime(2026, 7, 12, 12, 0, tzinfo=timezone.utc)


def _store(tmp_path: Path) -> OAuthTokenStore:
    return OAuthTokenStore(tmp_path / "oauth" / "tokens.json")


def _expired_youtube(**overrides: object) -> YouTubeTokenRecord:
    values: dict[str, object] = {
        "access_token": "old-youtube-access",
        "refresh_token": "old-youtube-refresh",
        "expires_at": NOW - timedelta(seconds=1),
        "scopes": ("youtube.upload",),
    }
    values.update(overrides)
    return YouTubeTokenRecord(**values)  # type: ignore[arg-type]


def _expired_tiktok(**overrides: object) -> TikTokTokenRecord:
    values: dict[str, object] = {
        "access_token": "old-tiktok-access",
        "refresh_token": "old-tiktok-refresh",
        "expires_at": NOW - timedelta(seconds=1),
        "refresh_expires_at": NOW + timedelta(days=30),
        "scopes": ("video.publish",),
        "open_id": "creator-1",
    }
    values.update(overrides)
    return TikTokTokenRecord(**values)  # type: ignore[arg-type]


def _youtube_credentials(**overrides: str) -> YouTubeOAuthCredentials:
    values = {
        "client_id": "youtube-client-id",
        "client_secret": "youtube-client-secret",
        "token_url": "https://oauth.example.test/youtube/token",
    }
    values.update(overrides)
    return YouTubeOAuthCredentials(**values)


def _tiktok_credentials(**overrides: str) -> TikTokOAuthCredentials:
    values = {
        "client_key": "tiktok-client-key",
        "client_secret": "tiktok-client-secret",
        "token_url": "https://oauth.example.test/tiktok/token",
    }
    values.update(overrides)
    return TikTokOAuthCredentials(**values)


def _form(request: httpx.Request) -> dict[str, list[str]]:
    return parse_qs(request.content.decode("utf-8"), keep_blank_values=True)


def test_token_records_redact_secrets_and_apply_expiry_skew() -> None:
    token = YouTubeTokenRecord(
        access_token="access-super-secret",
        refresh_token="refresh-super-secret",
        expires_at=NOW + timedelta(minutes=4),
    )

    rendered = repr(token)
    assert "access-super-secret" not in rendered
    assert "refresh-super-secret" not in rendered
    assert token.is_expiring(NOW, timedelta(minutes=5))
    assert not token.is_expiring(NOW, timedelta(minutes=3))


def test_credentials_from_environment_are_redacted() -> None:
    credentials = YouTubeOAuthCredentials.from_environment(
        {
            "YOUTUBE_CLIENT_ID": "environment-client-id",
            "YOUTUBE_CLIENT_SECRET": "environment-client-secret",
        }
    )

    rendered = repr(credentials)
    assert "environment-client-id" not in rendered
    assert "environment-client-secret" not in rendered
    assert credentials.token_url == "https://oauth2.googleapis.com/token"

    with pytest.raises(OAuthTokenError) as exc_info:
        TikTokOAuthCredentials.from_environment(
            {"TIKTOK_CLIENT_KEY": "must-not-appear"}
        )
    assert "must-not-appear" not in str(exc_info.value)


def test_environment_bootstrap_writes_typed_private_records_without_logging(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = _store(tmp_path)
    environment = {
        "YOUTUBE_ACCESS_TOKEN": "youtube-env-access",
        "YOUTUBE_REFRESH_TOKEN": "youtube-env-refresh",
        "YOUTUBE_TOKEN_EXPIRES_IN": "1800",
        "YOUTUBE_SCOPES": "youtube.upload youtube.readonly",
        "TIKTOK_ACCESS_TOKEN": "tiktok-env-access",
        "TIKTOK_REFRESH_TOKEN": "tiktok-env-refresh",
        "TIKTOK_TOKEN_EXPIRES_AT": str((NOW + timedelta(hours=2)).timestamp()),
        "TIKTOK_REFRESH_EXPIRES_IN": "86400",
        "TIKTOK_OPEN_ID": "creator-open-id",
    }

    with caplog.at_level(logging.DEBUG):
        providers = bootstrap_tokens_from_environment(store, environment, now=NOW)

    youtube = store.load("youtube")
    tiktok = store.load("tiktok")
    assert providers == ("youtube", "tiktok")
    assert isinstance(youtube, YouTubeTokenRecord)
    assert youtube.access_token == "youtube-env-access"
    assert youtube.expires_at == NOW + timedelta(minutes=30)
    assert youtube.scopes == ("youtube.upload", "youtube.readonly")
    assert isinstance(tiktok, TikTokTokenRecord)
    assert tiktok.refresh_expires_at == NOW + timedelta(days=1)
    assert tiktok.open_id == "creator-open-id"
    assert caplog.text == ""
    assert stat.S_IMODE(store.path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    lock_path = store.path.parent / f".{store.path.name}.lock"
    assert stat.S_IMODE(lock_path.stat().st_mode) == 0o600


def test_environment_bootstrap_does_not_overwrite_without_opt_in(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save(_expired_youtube(access_token="stored-access"))

    result = bootstrap_tokens_from_environment(
        store,
        {"YOUTUBE_ACCESS_TOKEN": "environment-access"},
        now=NOW,
    )

    assert result == ()
    assert store.load("youtube").access_token == "stored-access"  # type: ignore[union-attr]


def test_environment_bootstrap_redacts_invalid_expiry(tmp_path: Path) -> None:
    store = _store(tmp_path)
    secret = "youtube-access-must-not-appear"

    with pytest.raises(OAuthTokenError) as exc_info:
        bootstrap_tokens_from_environment(
            store,
            {
                "YOUTUBE_ACCESS_TOKEN": secret,
                "YOUTUBE_TOKEN_EXPIRES_IN": "nan",
            },
            now=NOW,
        )

    assert secret not in repr(exc_info.value)
    assert store.load("youtube") is None


def test_store_round_trip_preserves_both_typed_records_atomically(tmp_path: Path) -> None:
    store = _store(tmp_path)
    youtube = _expired_youtube()
    tiktok = _expired_tiktok()

    store.save(youtube)
    store.save(tiktok)

    assert store.load("youtube") == youtube
    assert store.load("tiktok") == tiktok
    assert not list(store.path.parent.glob("*.tmp"))
    payload = json.loads(store.path.read_text(encoding="utf-8"))
    assert set(payload) == {"youtube", "tiktok"}


def test_atomic_write_failure_retains_previous_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _store(tmp_path)
    original = _expired_youtube()
    store.save(original)

    def fail_replace(*_args: object, **_kwargs: object) -> None:
        raise OSError("simulated atomic replace failure")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(TokenStorageError):
        store.save(_expired_youtube(access_token="replacement-access"))

    assert store.load("youtube") == original
    assert not list(store.path.parent.glob("*.tmp"))


@pytest.mark.parametrize("mode", [0o644, 0o660])
def test_store_rejects_existing_token_file_with_broad_permissions(
    tmp_path: Path,
    mode: int,
) -> None:
    private = tmp_path / "oauth"
    private.mkdir(mode=0o700)
    token_path = private / "tokens.json"
    token_path.write_text("{}", encoding="utf-8")
    token_path.chmod(mode)

    with pytest.raises(PermissionError, match="0600"):
        OAuthTokenStore(token_path)


def test_store_rejects_non_private_parent(tmp_path: Path) -> None:
    parent = tmp_path / "oauth"
    parent.mkdir(mode=0o700)
    parent.chmod(0o755)

    with pytest.raises(PermissionError, match="0700"):
        OAuthTokenStore(parent / "tokens.json")


def test_store_rejects_parent_traversal_and_symlink_components(tmp_path: Path) -> None:
    with pytest.raises(TokenStorageError, match="traversal"):
        OAuthTokenStore(tmp_path / "oauth" / ".." / "tokens.json")

    real_parent = tmp_path / "real"
    real_parent.mkdir(mode=0o700)
    linked_parent = tmp_path / "linked"
    linked_parent.symlink_to(real_parent, target_is_directory=True)
    with pytest.raises(TokenStorageError, match="symlink"):
        OAuthTokenStore(linked_parent / "tokens.json")


def test_store_rejects_symlink_target_and_invalid_json(tmp_path: Path) -> None:
    private = tmp_path / "oauth"
    private.mkdir(mode=0o700)
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    outside.chmod(0o600)
    token_path = private / "tokens.json"
    token_path.symlink_to(outside)
    with pytest.raises(TokenStorageError, match="regular file"):
        OAuthTokenStore(token_path)

    token_path.unlink()
    token_path.write_text("not-json", encoding="utf-8")
    token_path.chmod(0o600)
    store = OAuthTokenStore(token_path)
    with pytest.raises(TokenStorageError, match="valid JSON"):
        store.load("youtube")


@pytest.mark.asyncio
async def test_fresh_token_is_returned_without_http_request(tmp_path: Path) -> None:
    store = _store(tmp_path)
    fresh = _expired_youtube(expires_at=NOW + timedelta(minutes=6))
    store.save(fresh)
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        manager = OAuthTokenManager(store, client=client, clock=lambda: NOW)
        returned = await manager.get_youtube_token(_youtube_credentials())

    assert returned == fresh
    assert calls == 0


@pytest.mark.asyncio
async def test_expiry_skew_refreshes_youtube_and_rotates_tokens(tmp_path: Path) -> None:
    store = _store(tmp_path)
    authorization_revision = "a" * 32
    store.save(
        _expired_youtube(
            expires_at=NOW + timedelta(minutes=4),
            authorization_revision=authorization_revision,
        )
    )
    seen_form: dict[str, list[str]] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_form.update(_form(request))
        return httpx.Response(
            200,
            json={
                "access_token": "new-youtube-access",
                "refresh_token": "rotated-youtube-refresh",
                "expires_in": 3600,
                "token_type": "Bearer",
                "scope": "youtube.upload youtube.readonly",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        manager = OAuthTokenManager(store, client=client, clock=lambda: NOW)
        token = await manager.get_youtube_token(_youtube_credentials())

    assert seen_form == {
        "client_id": ["youtube-client-id"],
        "client_secret": ["youtube-client-secret"],
        "grant_type": ["refresh_token"],
        "refresh_token": ["old-youtube-refresh"],
    }
    assert token.access_token == "new-youtube-access"
    assert token.refresh_token == "rotated-youtube-refresh"
    assert token.expires_at == NOW + timedelta(hours=1)
    assert token.scopes == ("youtube.upload", "youtube.readonly")
    assert token.authorization_revision == authorization_revision
    assert store.load("youtube") == token


@pytest.mark.asyncio
async def test_youtube_keeps_refresh_token_when_response_does_not_rotate_it(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    store.save(_expired_youtube())

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"access_token": "new-access", "expires_in": 900})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        manager = OAuthTokenManager(store, client=client, clock=lambda: NOW)
        token = await manager.get_youtube_token(_youtube_credentials())

    assert token.refresh_token == "old-youtube-refresh"


@pytest.mark.asyncio
async def test_tiktok_refresh_rotates_pair_and_updates_provider_metadata(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    store.save(_expired_tiktok())
    seen_form: dict[str, list[str]] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_form.update(_form(request))
        return httpx.Response(
            200,
            json={
                "access_token": "new-tiktok-access",
                "refresh_token": "rotated-tiktok-refresh",
                "expires_in": 7200,
                "refresh_expires_in": 2_592_000,
                "scope": "video.publish,user.info.basic",
                "open_id": "creator-2",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        manager = OAuthTokenManager(store, client=client, clock=lambda: NOW)
        token = await manager.get_tiktok_token(_tiktok_credentials())

    assert seen_form["client_key"] == ["tiktok-client-key"]
    assert seen_form["client_secret"] == ["tiktok-client-secret"]
    assert seen_form["refresh_token"] == ["old-tiktok-refresh"]
    assert token.access_token == "new-tiktok-access"
    assert token.refresh_token == "rotated-tiktok-refresh"
    assert token.expires_at == NOW + timedelta(hours=2)
    assert token.refresh_expires_at == NOW + timedelta(days=30)
    assert token.scopes == ("video.publish", "user.info.basic")
    assert token.open_id == "creator-2"
    assert store.load("tiktok") == token


@pytest.mark.asyncio
async def test_retries_only_transport_429_and_5xx_failures(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save(_expired_youtube())
    outcomes: list[object] = [
        httpx.ConnectError("temporary connection failure"),
        httpx.Response(429),
        httpx.Response(503),
        httpx.Response(200, json={"access_token": "eventual-access", "expires_in": 600}),
    ]
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        outcome = outcomes[calls]
        calls += 1
        if isinstance(outcome, Exception):
            raise outcome
        return outcome  # type: ignore[return-value]

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        manager = OAuthTokenManager(
            store,
            client=client,
            clock=lambda: NOW,
            max_refresh_attempts=4,
            retry_wait_seconds=0,
        )
        token = await manager.get_youtube_token(_youtube_credentials())

    assert calls == 4
    assert token.access_token == "eventual-access"


@pytest.mark.asyncio
async def test_tiktok_code_exchange_retries_transient_rate_limit(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429)
        return httpx.Response(
            200,
            json={
                "access_token": "authorized-access",
                "refresh_token": "authorized-refresh",
                "expires_in": 86400,
                "refresh_expires_in": 31536000,
                "scope": "video.publish",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        manager = OAuthTokenManager(
            store,
            client=client,
            clock=lambda: NOW,
            max_refresh_attempts=2,
            retry_wait_seconds=0,
        )
        token = await manager.exchange_tiktok_authorization_code(
            _tiktok_credentials(),
            code="temporary-code",
            redirect_uri="http://127.0.0.1:3455/callback/",
            code_verifier="v" * 64,
        )

    assert calls == 2
    assert token.access_token == "authorized-access"
    assert store.load("tiktok") == token


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [400, 401, 408])
async def test_non_transient_http_failures_are_not_retried(
    tmp_path: Path,
    status_code: int,
) -> None:
    store = _store(tmp_path)
    store.save(_expired_youtube())
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(status_code, json={"error": "old-youtube-refresh"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        manager = OAuthTokenManager(
            store,
            client=client,
            clock=lambda: NOW,
            retry_wait_seconds=0,
        )
        with pytest.raises(OAuthRefreshError) as exc_info:
            await manager.get_youtube_token(_youtube_credentials())

    assert calls == 1
    assert str(status_code) in str(exc_info.value)
    assert "old-youtube-refresh" not in str(exc_info.value)


@pytest.mark.asyncio
async def test_refresh_exposes_only_allowlisted_provider_error_code(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save(_expired_youtube())

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": "invalid_grant",
                "error_description": "revoked old-youtube-refresh",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        manager = OAuthTokenManager(store, client=client, clock=lambda: NOW)
        with pytest.raises(OAuthRefreshError) as exc_info:
            await manager.get_youtube_token(_youtube_credentials())

    assert exc_info.value.reason_code == "invalid_grant"
    assert "old-youtube-refresh" not in str(exc_info.value)


@pytest.mark.asyncio
async def test_exhausted_transport_error_is_redacted(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save(_expired_youtube())

    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(
            "transport leaked old-youtube-refresh and youtube-client-secret"
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        manager = OAuthTokenManager(
            store,
            client=client,
            clock=lambda: NOW,
            max_refresh_attempts=2,
            retry_wait_seconds=0,
        )
        with pytest.raises(OAuthRefreshError) as exc_info:
            await manager.get_youtube_token(_youtube_credentials())

    rendered = repr(exc_info.value)
    assert "old-youtube-refresh" not in rendered
    assert "youtube-client-secret" not in rendered
    assert exc_info.value.__cause__ is None


@pytest.mark.asyncio
async def test_invalid_success_response_is_not_retried_and_is_redacted(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    store.save(_expired_youtube())
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, text="old-youtube-refresh is not json")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        manager = OAuthTokenManager(
            store,
            client=client,
            clock=lambda: NOW,
            retry_wait_seconds=0,
        )
        with pytest.raises(OAuthRefreshError) as exc_info:
            await manager.get_youtube_token(_youtube_credentials())

    assert calls == 1
    assert "old-youtube-refresh" not in str(exc_info.value)


@pytest.mark.asyncio
async def test_missing_refresh_token_fails_without_request(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save(_expired_youtube(refresh_token=None))
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        manager = OAuthTokenManager(store, client=client, clock=lambda: NOW)
        with pytest.raises(OAuthRefreshError, match="not configured"):
            await manager.get_youtube_token(_youtube_credentials())

    assert calls == 0


@pytest.mark.asyncio
async def test_expired_tiktok_refresh_token_fails_without_request(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save(_expired_tiktok(refresh_expires_at=NOW + timedelta(minutes=4)))
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        manager = OAuthTokenManager(store, client=client, clock=lambda: NOW)
        with pytest.raises(OAuthRefreshError, match="has expired"):
            await manager.get_tiktok_token(_tiktok_credentials())

    assert calls == 0


@pytest.mark.asyncio
async def test_in_process_lock_coalesces_concurrent_refreshes(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save(_expired_youtube())
    calls = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return httpx.Response(200, json={"access_token": "shared-access", "expires_in": 600})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        manager = OAuthTokenManager(store, client=client, clock=lambda: NOW)
        tokens = await asyncio.gather(
            *(manager.get_youtube_token(_youtube_credentials()) for _ in range(8))
        )

    assert calls == 1
    assert {token.access_token for token in tokens} == {"shared-access"}


@pytest.mark.asyncio
async def test_cross_process_file_lock_coalesces_separate_managers(tmp_path: Path) -> None:
    store_one = _store(tmp_path)
    store_one.save(_expired_youtube())
    store_two = OAuthTokenStore(store_one.path)
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    first_calls = 0
    second_calls = 0

    async def first_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal first_calls
        first_calls += 1
        first_started.set()
        await release_first.wait()
        return httpx.Response(200, json={"access_token": "locked-access", "expires_in": 600})

    def second_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal second_calls
        second_calls += 1
        return httpx.Response(500)

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(first_handler)) as first_client,
        httpx.AsyncClient(transport=httpx.MockTransport(second_handler)) as second_client,
    ):
        first_manager = OAuthTokenManager(store_one, client=first_client, clock=lambda: NOW)
        second_manager = OAuthTokenManager(store_two, client=second_client, clock=lambda: NOW)
        first_task = asyncio.create_task(
            first_manager.get_youtube_token(_youtube_credentials())
        )
        await first_started.wait()
        second_task = asyncio.create_task(
            second_manager.get_youtube_token(_youtube_credentials())
        )
        await asyncio.sleep(0.05)
        assert not second_task.done()
        release_first.set()
        first_token, second_token = await asyncio.gather(first_task, second_task)

    assert first_calls == 1
    assert second_calls == 0
    assert first_token == second_token
    assert second_token.access_token == "locked-access"


@pytest.mark.asyncio
async def test_refresh_lock_blocks_while_another_process_holds_it(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save(_expired_youtube())
    lock_path = store.path.parent / f".{store.path.name}.lock"
    child_script = """
import fcntl
import os
import sys

fd = os.open(sys.argv[1], os.O_RDWR | os.O_NOFOLLOW)
fcntl.flock(fd, fcntl.LOCK_EX)
print("locked", flush=True)
sys.stdin.readline()
fcntl.flock(fd, fcntl.LOCK_UN)
os.close(fd)
"""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        child_script,
        str(lock_path),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    assert process.stdout is not None
    assert await process.stdout.readline() == b"locked\n"
    entered = asyncio.Event()

    async def acquire() -> None:
        async with store.refresh_lock():
            entered.set()

    acquire_task = asyncio.create_task(acquire())
    await asyncio.sleep(0.05)
    assert not entered.is_set()
    assert process.stdin is not None
    process.stdin.write(b"release\n")
    await process.stdin.drain()
    await asyncio.wait_for(acquire_task, timeout=2)
    assert await process.wait() == 0
    assert entered.is_set()
