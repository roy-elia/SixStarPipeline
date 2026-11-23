"""Agent that gathers bounded niche metadata signals for Agent 4."""

from __future__ import annotations

from contextlib import AsyncExitStack

from config import get_settings
from models import PipelineState, Platform
from services.scraper import ScraperService
from services.trend_intelligence import TrendIntelligenceService


async def run_trend_intelligence(state: PipelineState) -> dict:
    """Build a public metadata trend profile without downloading trend media."""

    state = PipelineState.model_validate(state)
    settings = get_settings()
    if not settings.trend_intelligence_enabled:
        return {
            "trend_profile": None,
            "logs": [*state.logs, "Trend intelligence is disabled by configuration."],
        }

    if settings.trend_intelligence_external_search_enabled:
        trend_platform = Platform.YOUTUBE_SHORTS
    else:
        trend_platform = (
            Platform.TIKTOK
            if Platform.TIKTOK in {state.source_platform, state.destination_platform}
            else state.source_platform
        )
    service = TrendIntelligenceService(settings=settings)
    async with AsyncExitStack() as stack:
        scraper = None
        if settings.trend_intelligence_external_search_enabled:
            scraper = await stack.enter_async_context(ScraperService(settings=settings))
        profile = await service.collect(
            seed_videos=state.scouted_videos,
            trend_platform=trend_platform,
            scraper=scraper,
        )

    return {
        "trend_profile": profile.model_dump(mode="json"),
        "logs": [
            *state.logs,
            (
                f"Trend intelligence analyzed {profile.sample_size} public metadata "
                f"sample(s) for {profile.platform.value}"
                + (
                    " with bounded external search."
                    if profile.external_search_used
                    else " from the existing discovery pool."
                )
            ),
        ],
    }
