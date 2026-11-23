"""Audit, reconcile, or erase locally retained YouTube API data."""

from __future__ import annotations

import argparse
import asyncio
import json
from typing import Sequence

from config import get_settings
from services.youtube_data_lifecycle import YouTubeDataLifecycleService


DELETE_CONFIRMATION = "DELETE-YOUTUBE-DATA"


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("audit", help="Report retention and reconciliation status.")
    reconcile = commands.add_parser(
        "reconcile",
        help="Verify authorization and stored video existence, then enforce retention.",
    )
    reconcile.add_argument(
        "--apply",
        action="store_true",
        help="Delete missing and expired rows and write a reconciliation receipt.",
    )
    erase = commands.add_parser(
        "revoke-and-delete",
        help="Revoke Google access and delete locally stored YouTube API data.",
    )
    erase.add_argument("--confirm", required=True)
    return parser.parse_args(argv)


async def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    if args.command == "revoke-and-delete" and args.confirm != DELETE_CONFIRMATION:
        raise ValueError(f"confirmation must be exactly {DELETE_CONFIRMATION}")
    async with YouTubeDataLifecycleService(get_settings()) as service:
        if args.command == "audit":
            result = service.audit()
        elif args.command == "reconcile":
            result = await service.reconcile(apply=args.apply)
        else:
            result = await service.revoke_and_delete()
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
