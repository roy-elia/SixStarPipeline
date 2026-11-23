"""One-time local TikTok desktop OAuth bootstrap command."""

from __future__ import annotations

import argparse
import asyncio
import json
import webbrowser
from collections.abc import Sequence

from config import get_settings
from services.oauth_tokens import OAuthTokenError
from services.tiktok_oauth import (
    DEFAULT_TIKTOK_OAUTH_SCOPES,
    TikTokDesktopOAuthService,
)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Authorize this Mac to publish private TikTok test posts.",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Print the authorization URL without opening the default browser.",
    )
    parser.add_argument(
        "--scopes",
        nargs="+",
        default=list(DEFAULT_TIKTOK_OAUTH_SCOPES),
        help="TikTok OAuth scopes; video.publish is always required.",
    )
    parser.add_argument(
        "--paste-redirect",
        action="store_true",
        help=(
            "Do not listen for the callback; paste the URL the browser landed "
            "on instead. Use when the registered redirect host is unreachable, "
            "which is the normal state of a Cloudflare quick tunnel."
        ),
    )
    return parser.parse_args(argv)


async def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    settings = get_settings()
    try:
        async with TikTokDesktopOAuthService(settings=settings) as service:
            request = service.create_authorization_request(args.scopes)
            print("Open this temporary TikTok authorization URL:")
            print(request.url)
            if args.paste_redirect:
                if not args.no_browser:
                    await asyncio.to_thread(webbrowser.open, request.url, 2, True)
                print()
                print(
                    "Approve it in the browser. It will then fail to load the "
                    "redirect page, which is expected -- the address bar still "
                    "holds the code."
                )
                pasted = await asyncio.to_thread(
                    input, "Paste that full address here: "
                )
                token = await service.authorize_with_redirect_url(request, pasted)
            else:
                token = await service.authorize(
                    request,
                    launch_browser=not args.no_browser,
                )
    except (OAuthTokenError, ValueError) as exc:
        print(json.dumps({"authorized": False, "error": str(exc)}, indent=2))
        return 1

    if settings.tiktok_draft_route_enabled:
        operator_action = (
            "Finish each approved upload from TikTok's Inbox notification."
        )
    elif settings.tiktok_client_audited:
        operator_action = None
    else:
        operator_action = (
            "Submit the TikTok Content Posting API audit before enabling public "
            "Direct Post."
        )
    print(
        json.dumps(
            {
                "authorized": True,
                "scopes": list(token.scopes),
                "access_token_expires_at": token.expires_at.isoformat(),
                "refresh_token_expires_at": (
                    token.refresh_expires_at.isoformat()
                    if token.refresh_expires_at is not None
                    else None
                ),
                "token_store": str(settings.oauth_token_store_path),
                "next_setting": "OAUTH_REFRESH_ENABLED=true",
                "client_audited": settings.tiktok_client_audited,
                "publication_mode": (
                    "inbox" if settings.tiktok_draft_route_enabled else "direct_post"
                ),
                "public_post_ready": bool(
                    not settings.tiktok_draft_route_enabled
                    and settings.tiktok_client_audited
                    and settings.allow_public_posts
                    and settings.tiktok_privacy_level == "PUBLIC_TO_EVERYONE"
                ),
                "operator_action": operator_action,
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
