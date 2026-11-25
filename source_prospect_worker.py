"""Refresh isolated source prospects before scheduled candidate preparation."""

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
from services.source_registry import SourceRegistry
from services.telegram import send_operational_alert


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Refresh free public GTA 6 prospects without granting rights."
    )
    parser.add_argument("--runs-dir", type=Path, default=Path("runs"))
    parser.add_argument(
        "--accounts",
        nargs="+",
        default=None,
        help="Defaults to SOURCE_PROSPECT_ACCOUNTS.",
    )
    return parser.parse_args(argv)


async def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    settings = get_settings()
    if not settings.source_prospect_refresh_enabled:
        print(json.dumps({"source_prospects": "disabled"}, sort_keys=True))
        return 0
    accounts = args.accounts or sorted(settings.source_prospect_accounts)
    if not accounts:
        print(json.dumps({"source_prospects": "no_prospects"}, sort_keys=True))
        return 0
    runs_dir = args.runs_dir.expanduser().resolve()
    result = await discover_source_prospects(
        settings=settings,
        registry=SourceRegistry(settings, runs_dir=runs_dir),
        rights=RightsLedger.from_settings(settings),
        accounts=accounts,
        source=Platform.TIKTOK,
        destination=Platform.YOUTUBE_SHORTS,
        minimum_interval_seconds=(
            settings.source_prospect_refresh_interval_seconds
        ),
    )
    if settings.source_prospect_alerts_enabled:
        promoted = result["promoted"]
        if promoted:
            handles = ", ".join(f"@{item}" for item in promoted)
            await send_operational_alert(
                "Activated rights-cleared TikTok source profiles: "
                f"{handles}. Candidate preparation will run in this cycle.",
                settings=settings,
            )
        blocked = result["new_relevant_without_rights"]
        if blocked:
            handles = ", ".join(f"@{item}" for item in blocked)
            await send_operational_alert(
                "New relevant TikTok GTA 6 prospects remain blocked from use: "
                f"{handles}. Add only handles covered by documented TikTok-to-"
                "YouTube rights to APPROVED_SOURCE_ACCOUNTS and the rights ledger.",
                settings=settings,
            )
    print(
        json.dumps(
            {"source_prospects": "completed", **result},
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
