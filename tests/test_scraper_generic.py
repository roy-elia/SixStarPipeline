"""Generic scraper cache tests that prevent repeated paid requests."""

from __future__ import annotations

import httpx
import pytest

from config import Settings
from models import Platform
from services.scraper import ScraperService


@pytest.mark.asyncio
async def test_generic_provider_reuses_private_ttl_cache(tmp_path) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            json={
                "videos": [
                    {
                        "id": "video-1",
                        "video_url": "https://www.youtube.com/shorts/video-1",
                        "views": 500_000,
                        "comments": 2_000,
                        "saves": 1_000,
                        "title": "Alcaraz rally winner",
                    }
                ]
            },
        )

    settings = Settings(
        mock_mode=False,
        mock_scraper=False,
        mock_strategist=True,
        mock_renderer=True,
        mock_telegram=True,
        mock_optimizer=True,
        mock_publisher=True,
        scraper_provider="generic",
        youtube_discovery_provider="configured",
        scraper_api_key="test-key",
        scraper_cache_dir=tmp_path / "cache",
        scraper_cache_ttl_seconds=3600,
        _env_file=None,
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = ScraperService(settings=settings, client=client)

    first = await service.fetch_recent_videos("example_creator_b", Platform.YOUTUBE_SHORTS)
    second = await service.fetch_recent_videos("example_creator_b", Platform.YOUTUBE_SHORTS)
    await service.aclose()
    await client.aclose()

    assert calls == 1
    assert first == second
    assert first[0].source_id == "video-1"
