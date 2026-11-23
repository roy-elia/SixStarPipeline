"""Refresh the secret-free YouTube OAuth health verdict for supervisors."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Sequence

import httpx

from config import get_settings
from services.oauth_tokens import (
    OAuthRefreshError,
    OAuthTokenError,
    OAuthTokenStore,
)
from services.publisher import YouTubeShortsPublisher
from services.youtube_oauth_health import YouTubeOAuthHealthStore
from services.youtube_oauth import YOUTUBE_PLAYLIST_SCOPE
from services.youtube_performance import REQUIRED_YOUTUBE_PERFORMANCE_SCOPES


YOUTUBE_UPLOAD_SCOPE = "https://www.googleapis.com/auth/youtube.upload"
EXIT_OAUTH_UNHEALTHY_ALERT = 24
EXIT_OAUTH_UNHEALTHY_SILENT = 25
OPERATOR_FAILURE_RETRY_SECONDS = 3600.0
_OPERATOR_FAILURE_CODES = frozenset(
    {
        "expected_channel_missing",
        "refresh_disabled",
        "refresh_token_missing",
        "scopes_unknown",
        "upload_scope_missing",
        "performance_scope_missing",
        "playlist_scope_missing",
        "oauth_invalid_client",
        "oauth_invalid_grant",
        "oauth_invalid_request",
        "oauth_invalid_scope",
        "oauth_unauthorized_client",
        "oauth_unsupported_grant_type",
        "oauth_refresh_rejected",
        "provider_auth_rejected",
    }
)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Validate cached YouTube OAuth health without exposing tokens."
    )
    parser.add_argument("--runs-dir", type=Path, default=Path("runs"))
    return parser.parse_args(argv)


async def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    settings = get_settings()
    if not settings.youtube_oauth_health_enabled:
        print(json.dumps({"youtube_oauth_health": "disabled"}, sort_keys=True))
        return 0

    store = YouTubeOAuthHealthStore(
        settings,
        runs_dir=args.runs_dir.expanduser().resolve(),
    )
    revision = store.token_revision(settings)
    cached = store.current(token_revision=revision)
    if cached is not None:
        print(
            json.dumps(
                {
                    "youtube_oauth_health": "cached",
                    "ready": cached.ready,
                    "reason_code": cached.reason_code,
                    "valid_until": cached.valid_until.isoformat(),
                },
                sort_keys=True,
            )
        )
        if cached.ready:
            return 0
        return (
            EXIT_OAUTH_UNHEALTHY_ALERT
            if store.consume_notification_transition(cached)
            else EXIT_OAUTH_UNHEALTHY_SILENT
        )

    expected = settings.youtube_expected_channel_id or "unconfigured"
    ready = False
    reason = "unknown"
    observed: str | None = None
    try:
        if not settings.youtube_expected_channel_id:
            raise _HealthFailure("expected_channel_missing")
        if not settings.oauth_refresh_enabled:
            raise _HealthFailure("refresh_disabled")
        record = OAuthTokenStore(settings.oauth_token_store_path).load("youtube")
        if record is None or not record.refresh_token:
            raise _HealthFailure("refresh_token_missing")
        granted = {scope.casefold() for scope in record.scopes}
        if not granted:
            raise _HealthFailure("scopes_unknown")
        if YOUTUBE_UPLOAD_SCOPE.casefold() not in granted:
            raise _HealthFailure("upload_scope_missing")
        if settings.youtube_performance_enabled:
            required = {
                scope.casefold() for scope in REQUIRED_YOUTUBE_PERFORMANCE_SCOPES
            }
            if not required.issubset(granted):
                raise _HealthFailure("performance_scope_missing")
        if (
            settings.youtube_playlist_filing_enabled
            and YOUTUBE_PLAYLIST_SCOPE.casefold() not in granted
        ):
            raise _HealthFailure("playlist_scope_missing")
        async with YouTubeShortsPublisher(settings=settings) as publisher:
            identity = await publisher.fetch_channel_identity()
        observed = identity.channel_id
        ready = True
        reason = "ready"
    except _HealthFailure as exc:
        reason = exc.reason_code
    except OAuthRefreshError as exc:
        reason = (
            f"oauth_{exc.reason_code}"
            if exc.reason_code is not None
            else "oauth_refresh_rejected"
        )
    except OAuthTokenError:
        reason = "oauth_refresh_rejected"
    except httpx.HTTPStatusError as exc:
        reason = (
            "provider_auth_rejected"
            if exc.response.status_code in {400, 401, 403}
            else "provider_unavailable"
        )
    except (httpx.TimeoutException, httpx.TransportError):
        reason = "provider_unavailable"
    except Exception:  # noqa: BLE001 - diagnostics intentionally store type-free code
        reason = "channel_verification_failed"

    # The provider check may refresh and rewrite the token store. Bind the verdict
    # to the revision that exists after the check, not the stale pre-check revision
    # used for the cache lookup.
    revision = store.token_revision(settings)
    health = store.save(
        ready=ready,
        reason_code=reason,
        expected_channel_id=expected,
        observed_channel_id=observed,
        token_revision=revision,
        ttl_seconds=(
            OPERATOR_FAILURE_RETRY_SECONDS
            if not ready and reason in _OPERATOR_FAILURE_CODES
            else None
        ),
    )
    alert = store.consume_notification_transition(health)
    print(
        json.dumps(
            {
                "youtube_oauth_health": "checked",
                "ready": ready,
                "reason_code": reason,
                "valid_until": health.valid_until.isoformat(),
                "alert": alert,
            },
            sort_keys=True,
        )
    )
    if ready:
        return 0
    return EXIT_OAUTH_UNHEALTHY_ALERT if alert else EXIT_OAUTH_UNHEALTHY_SILENT


class _HealthFailure(RuntimeError):
    def __init__(self, reason_code: str) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
