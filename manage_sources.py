"""Manage runtime source health without granting or modifying rights."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Sequence

from config import get_settings
from models import Platform
from services.rights_ledger import RightsLedger
from services.source_prospect_discovery import discover_source_prospects
from services.source_registry import SourceProspect, SourceRegistry


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Manage rights-gated runtime source profiles."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    for command in ("add", "enable", "disable"):
        child = subparsers.add_parser(command)
        child.add_argument("account")
        child.add_argument("--source", default=Platform.TIKTOK.value)
        child.add_argument("--destination", default=Platform.YOUTUBE_SHORTS.value)
        child.add_argument("--runs-dir", type=Path, default=Path("runs"))
    listing = subparsers.add_parser("list")
    listing.add_argument("--source", default=Platform.TIKTOK.value)
    listing.add_argument("--destination", default=Platform.YOUTUBE_SHORTS.value)
    listing.add_argument("--runs-dir", type=Path, default=Path("runs"))
    prospects = subparsers.add_parser(
        "prospects",
        help="List isolated public prospects without granting source access.",
    )
    prospects.add_argument("--source", default=Platform.TIKTOK.value)
    prospects.add_argument(
        "--destination",
        default=Platform.YOUTUBE_SHORTS.value,
    )
    prospects.add_argument("--runs-dir", type=Path, default=Path("runs"))
    discover = subparsers.add_parser(
        "discover",
        help="Run free metadata-only probes and promote only authorized profiles.",
    )
    discover.add_argument(
        "--accounts",
        nargs="+",
        default=None,
        help="Defaults to SOURCE_PROSPECT_ACCOUNTS.",
    )
    discover.add_argument("--source", default=Platform.TIKTOK.value)
    discover.add_argument(
        "--destination",
        default=Platform.YOUTUBE_SHORTS.value,
    )
    discover.add_argument("--runs-dir", type=Path, default=Path("runs"))
    return parser.parse_args(argv)


def _prospect_projection(prospect: SourceProspect) -> dict[str, object]:
    return {
        "account": prospect.account,
        "prospect_state": prospect.prospect_state,
        "candidate_count": prospect.candidate_count,
        "tennis_candidate_count": prospect.tennis_candidate_count,
        "max_view_count": prospect.max_view_count,
        "reason_code": prospect.reason_code,
        "consecutive_irrelevant": prospect.consecutive_irrelevant,
        "last_checked_at": prospect.last_checked_at.isoformat(),
    }


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    settings = get_settings()
    source = Platform(args.source)
    destination = Platform(args.destination)
    registry = SourceRegistry(
        settings,
        runs_dir=args.runs_dir.expanduser().resolve(),
    )
    if args.command == "prospects":
        print(
            json.dumps(
                [
                    _prospect_projection(prospect)
                    for prospect in registry.list_prospects(
                        source_platform=source,
                        destination_platform=destination,
                    )
                ],
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    if args.command == "discover":
        accounts = args.accounts or sorted(settings.source_prospect_accounts)
        if not accounts:
            raise SystemExit("No prospects: pass --accounts or set SOURCE_PROSPECT_ACCOUNTS.")
        result = asyncio.run(
            discover_source_prospects(
                settings=settings,
                registry=registry,
                rights=RightsLedger.from_settings(settings),
                accounts=accounts,
                source=source,
                destination=destination,
            )
        )
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    if args.command == "list":
        records = registry.list_health(
            source_platform=source,
            destination_platform=destination,
        )
        print(
            json.dumps(
                [
                    {
                        "account": record.account,
                        "enabled": record.enabled,
                        "health_state": record.health_state,
                        "reason_code": record.reason_code,
                        "candidate_count": record.candidate_count,
                        "tennis_candidate_count": record.tennis_candidate_count,
                        "max_view_count": record.max_view_count,
                        "last_checked_at": (
                            record.last_checked_at.isoformat()
                            if record.last_checked_at
                            else None
                        ),
                    }
                    for record in records
                ],
                indent=2,
                sort_keys=True,
            )
        )
        return 0

    account = SourceRegistry.normalize_account(args.account)
    if args.command in {"add", "enable"}:
        if account not in settings.approved_source_accounts:
            raise ValueError("source is not in APPROVED_SOURCE_ACCOUNTS")
        grant = RightsLedger.from_settings(settings).active_grant_for(
            source_account=account,
            source_platform=source,
            destination_platform=destination,
            destination_territory=settings.destination_territory,
        )
        if grant is None:
            raise ValueError("source lacks an active rights grant for this route")
    if args.command == "add":
        registry.register_many(
            [account],
            source_platform=source,
            destination_platform=destination,
        )
        action = "registered"
    else:
        registry.set_enabled(
            account,
            source_platform=source,
            destination_platform=destination,
            enabled=args.command == "enable",
        )
        action = "enabled" if args.command == "enable" else "disabled"
    print(
        json.dumps(
            {
                "account": account,
                "action": action,
                "source": source.value,
                "destination": destination.value,
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
