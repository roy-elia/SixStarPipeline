"""Rights-isolated, metadata-only discovery of public tennis source prospects."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Literal, Sequence

from config import Settings
from models import Platform
from services.rights_ledger import RightsLedger
from services.scraper import ScraperService, TikTokProfileDiscoveryError
from services.source_quality import source_content_score
from services.source_registry import SourceProspect, SourceRegistry


DEFAULT_TIKTOK_TENNIS_PROSPECTS = (
    "carlosalcaraz",
    "djokernole",
    "atptour",
    "wta",
    "usopen",
    "ausopen",
    "rolandgarros",
    "wimbledon",
    "mutuamadridopen",
)
PROSPECT_DISCOVERY_BASIS = "official_tennis_ecosystem"
IRRELEVANT_PROSPECT_RETIREMENT_THRESHOLD = 3


async def discover_source_prospects(
    *,
    settings: Settings,
    registry: SourceRegistry,
    rights: RightsLedger,
    accounts: Sequence[str],
    source: Platform,
    destination: Platform,
    minimum_interval_seconds: int = 0,
) -> dict[str, object]:
    """Refresh due prospects and promote only independently authorized profiles."""

    if source != Platform.TIKTOK:
        raise ValueError("prospect discovery currently supports TikTok only")
    if not settings.uses_local_tiktok_discovery(source):
        raise ValueError("prospect discovery requires free local TikTok discovery")
    if minimum_interval_seconds < 0:
        raise ValueError("prospect refresh interval cannot be negative")
    normalized = tuple(
        dict.fromkeys(SourceRegistry.normalize_account(item) for item in accounts)
    )
    now = datetime.now(timezone.utc)
    existing = {
        prospect.account: prospect
        for prospect in registry.list_prospects(
            source_platform=source,
            destination_platform=destination,
        )
    }
    promoted: list[str] = []
    newly_blocked: list[str] = []

    def promote(
        prospect: SourceProspect,
    ) -> Literal["irrelevant", "blocked", "active", "promoted"]:
        if prospect.prospect_state != "relevant":
            return "irrelevant"
        account = prospect.account
        if account not in settings.approved_source_accounts:
            return "blocked"
        grant = rights.active_grant_for(
            source_account=account,
            source_platform=source,
            destination_platform=destination,
            destination_territory=settings.destination_territory,
        )
        if grant is None:
            return "blocked"
        current = registry.get(
            account,
            source_platform=source,
            destination_platform=destination,
        )
        if current is not None:
            return "active"
        registry.register_many(
            [account],
            source_platform=source,
            destination_platform=destination,
        )
        registry.record_success(
            account,
            source_platform=source,
            destination_platform=destination,
            candidate_count=prospect.candidate_count,
            tennis_candidate_count=prospect.tennis_candidate_count,
            max_view_count=prospect.max_view_count,
        )
        promoted.append(account)
        return "promoted"

    for account in normalized:
        prospect = existing.get(account)
        if prospect is not None:
            promote(prospect)

    cutoff = now - timedelta(seconds=minimum_interval_seconds)
    due = [
        account
        for account in normalized
        if (
            account not in existing
            or (
                existing[account].last_checked_at <= cutoff
                and existing[account].consecutive_irrelevant
                < IRRELEVANT_PROSPECT_RETIREMENT_THRESHOLD
            )
        )
    ]
    retired = [
        account
        for account in normalized
        if (
            account in existing
            and existing[account].consecutive_irrelevant
            >= IRRELEVANT_PROSPECT_RETIREMENT_THRESHOLD
        )
    ]
    semaphore = asyncio.Semaphore(settings.tiktok_local_discovery_concurrency)

    async with ScraperService(settings=settings) as scraper:
        async def probe(account: str) -> None:
            previous = existing.get(account)
            async with semaphore:
                try:
                    videos = await scraper.fetch_recent_videos(account, source)
                except Exception as exc:  # noqa: BLE001 - stable codes only
                    reason = (
                        exc.reason_code
                        if isinstance(exc, TikTokProfileDiscoveryError)
                        else "provider_unavailable"
                    )
                    registry.record_prospect(
                        account,
                        source_platform=source,
                        destination_platform=destination,
                        prospect_state="unavailable",
                        candidate_count=0,
                        tennis_candidate_count=0,
                        max_view_count=0,
                        reason_code=reason,
                        discovery_basis=PROSPECT_DISCOVERY_BASIS,
                    )
                    return
                tennis_count = sum(
                    1 for video in videos if source_content_score(video) > 0
                )
                relevant = tennis_count > 0
                registry.record_prospect(
                    account,
                    source_platform=source,
                    destination_platform=destination,
                    prospect_state="relevant" if relevant else "irrelevant",
                    candidate_count=len(videos),
                    tennis_candidate_count=tennis_count,
                    max_view_count=max(
                        (video.view_count for video in videos),
                        default=0,
                    ),
                    reason_code=None if relevant else "no_tennis_candidates",
                    discovery_basis=PROSPECT_DISCOVERY_BASIS,
                )
                refreshed = next(
                    item
                    for item in registry.list_prospects(
                        source_platform=source,
                        destination_platform=destination,
                    )
                    if item.account == account
                )
                was_relevant = (
                    previous is not None
                    and previous.prospect_state == "relevant"
                )
                promotion_state = promote(refreshed)
                if (
                    relevant
                    and promotion_state == "blocked"
                    and not was_relevant
                ):
                    newly_blocked.append(account)

        await asyncio.gather(*(probe(account) for account in due))

    prospects = registry.list_prospects(
        source_platform=source,
        destination_platform=destination,
    )
    relevant_accounts = [
        prospect.account
        for prospect in prospects
        if prospect.account in normalized and prospect.prospect_state == "relevant"
    ]
    return {
        "configured": len(normalized),
        "probed": len(due),
        "skipped_fresh": len(normalized) - len(due) - len(retired),
        "retired_irrelevant": sorted(retired),
        "relevant": relevant_accounts,
        "promoted": sorted(promoted),
        "new_relevant_without_rights": sorted(newly_blocked),
        "rights_gate_bypassed": False,
    }
