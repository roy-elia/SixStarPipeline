"""One-time local YouTube desktop OAuth bootstrap command."""

from __future__ import annotations

import argparse
import asyncio
import json
from collections.abc import Sequence

from config import get_settings
from services.oauth_tokens import OAuthTokenError
from services.youtube_oauth import (
    YouTubeDesktopOAuthService,
)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Authorize this Mac to publish YouTube Shorts and read bounded "
            "performance metrics for posts it owns."
        )
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Print the authorization URL without opening the default browser.",
    )
    parser.add_argument(
        "--scopes",
        nargs="+",
        default=None,
        help=(
            "YouTube OAuth scopes; defaults include upload, channel-read, and "
            "read-only analytics access, plus the optional playlist scope only "
            "when playlist filing is enabled."
        ),
    )
    return parser.parse_args(argv)


async def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    settings = get_settings()
    try:
        async with YouTubeDesktopOAuthService(settings=settings) as service:
            request = service.create_authorization_request(args.scopes)
            print("Opening the temporary Google authorization URL in your browser...")
            if args.no_browser:
                print(request.url)
            token = await service.authorize(
                request,
                launch_browser=not args.no_browser,
            )
    except (OAuthTokenError, ValueError) as exc:
        print(json.dumps({"authorized": False, "error": str(exc)}, indent=2))
        return 1

    operator_action: str | None = None
    if not settings.youtube_oauth_consent_in_production:
        operator_action = (
            "Publish the Google OAuth consent screen to Production, "
            "then set YOUTUBE_OAUTH_CONSENT_IN_PRODUCTION=true."
        )
    elif (
        not settings.youtube_oauth_personal_use_only
        and not settings.youtube_oauth_scope_verification_complete
    ):
        operator_action = (
            "Complete Google OAuth scope verification before the next "
            "authorization, then set "
            "YOUTUBE_OAUTH_SCOPE_VERIFICATION_COMPLETE=true."
        )

    print(
        json.dumps(
            {
                "authorized": True,
                "scopes": list(token.scopes),
                "access_token_expires_at": token.expires_at.isoformat(),
                "token_store": str(settings.oauth_token_store_path),
                "next_setting": "OAUTH_REFRESH_ENABLED=true",
                "consent_screen_in_production": (
                    settings.youtube_oauth_consent_in_production
                ),
                "scope_verification_complete": (
                    settings.youtube_oauth_scope_verification_complete
                ),
                "personal_use_only": settings.youtube_oauth_personal_use_only,
                "operator_action": operator_action,
                "authorization_notice": (
                    "Personal-use app: Google does not review this configuration. "
                    "The owner may continue through the unverified-app warning; "
                    "the 100-new-user cap remains."
                    if settings.youtube_oauth_personal_use_only
                    and not settings.youtube_oauth_scope_verification_complete
                    else None
                ),
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
