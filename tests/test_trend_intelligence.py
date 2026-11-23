"""Tests for bounded niche metadata trend signals."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from agents.trend_intelligence import run_trend_intelligence
from config import Settings
from models import PipelineState, Platform, SourceVideoAsset, TrendMetadataProfile
from services.trend_intelligence import TrendIntelligenceService


def _video(
    source_id: str,
    *,
    views: int,
    text: str,
) -> SourceVideoAsset:
    return SourceVideoAsset(
        platform=Platform.TIKTOK,
        origin_account="tennis-channel",
        video_url=f"https://www.tiktok.com/@tennis-channel/video/{source_id}",
        source_id=source_id,
        view_count=views,
        like_count=views // 10,
        share_count=views // 100,
        comment_count=views // 200,
        save_count=views // 500,
        audio_id="match-audio",
        raw_transcript=text,
    )


def test_profile_ranks_metadata_and_extracts_reusable_patterns(tmp_path) -> None:
    settings = Settings(
        trend_intelligence_max_samples=2,
        trend_intelligence_max_examples=2,
        _env_file=None,
    )
    service = TrendIntelligenceService(settings=settings)
    profile = service.build_profile(
        [
            _video(
                "low",
                views=100_000,
                text="A long rally #Tennis #Rally",
            ),
            _video(
                "high",
                views=900_000,
                text="Match point drama #Tennis #MatchPoint",
            ),
            _video(
                "duplicate",
                views=50_000,
                text="Duplicate should be outside the sample",
            ),
        ],
        trend_platform=Platform.TIKTOK,
    )

    assert isinstance(profile, TrendMetadataProfile)
    assert profile.sample_size == 2
    assert profile.observed_titles[0] == "Match point drama #Tennis #MatchPoint"
    assert profile.recurring_hashtags == ["#tennis", "#matchpoint", "#rally"]
    assert profile.recurring_tags == ["tennis", "matchpoint", "rally"]
    assert "match point" in profile.recurring_phrases
    assert profile.generated_at.tzinfo == timezone.utc


@pytest.mark.asyncio
async def test_external_search_is_optional_and_uses_bounded_queries() -> None:
    settings = Settings(
        youtube_discovery_provider="yt_dlp",
        trend_intelligence_external_search_enabled=True,
        trend_intelligence_queries=("tennis match point", "tennis hot shot"),
        _env_file=None,
    )
    searched: list[bool] = []

    class FakeScraper:
        async def search_youtube_trend_videos(self) -> list[SourceVideoAsset]:
            searched.append(True)
            return [
                _video(
                    "external",
                    views=2_000_000,
                    text="The point of the match #Tennis #PointOfTheMatch",
                )
            ]

    profile = await TrendIntelligenceService(settings=settings).collect(
        seed_videos=[],
        trend_platform=Platform.YOUTUBE_SHORTS,
        scraper=FakeScraper(),  # type: ignore[arg-type]
    )

    assert searched == [True]
    assert profile.external_search_used is True
    assert profile.sample_size == 1
    assert "#pointofthematch" in profile.recurring_hashtags


@pytest.mark.asyncio
async def test_agent_populates_profile_without_external_search(monkeypatch) -> None:
    settings = Settings(
        trend_intelligence_enabled=True,
        trend_intelligence_external_search_enabled=False,
        _env_file=None,
    )
    monkeypatch.setattr("agents.trend_intelligence.get_settings", lambda: settings)
    state = PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        target_accounts=["example_creator_b"],
        scouted_videos=[
            _video(
                "seed",
                views=500_000,
                text="Alcaraz wins the rally #Tennis",
            )
        ],
    )

    update = await run_trend_intelligence(state)

    profile = TrendMetadataProfile.model_validate(update["trend_profile"])
    assert profile.platform == Platform.TIKTOK
    assert profile.external_search_used is False
    assert profile.sample_size == 1
    assert "Trend intelligence analyzed 1" in update["logs"][-1]
