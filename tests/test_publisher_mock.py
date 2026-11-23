"""Mock-mode tests for publishing wrappers."""

from __future__ import annotations

import pytest

from config import Settings
from models import (
    OptimizedMetadata,
    Platform,
    RenderProvider,
    RenderedAsset,
    YouTubePostDisclosure,
)
from services.publisher import PublishingService, TikTokPublisher, YouTubeShortsPublisher


@pytest.mark.asyncio
async def test_publishing_service_mock_mode_returns_platform_urls() -> None:
    settings = Settings(mock_mode=True, _env_file=None)
    asset = RenderedAsset(
        provider=RenderProvider.REMOTION,
        render_id="render-1",
        output_path="runs/render-1/render-1.mp4",
    )
    metadata = OptimizedMetadata(
        platform=Platform.YOUTUBE_SHORTS,
        title="Alcaraz return winner",
        caption="Alcaraz return timing or movement? Pick one.",
        hashtags=["#tennis", "#alcaraz"],
    )

    claimed: list[Platform] = []
    async with PublishingService(settings=settings) as service:
        result = await service.dispatch_to_platforms(
            asset=asset,
            metadata=metadata,
            platforms=[Platform.YOUTUBE_SHORTS, Platform.TIKTOK],
            youtube_post_disclosure=YouTubePostDisclosure(
                contains_synthetic_media=False,
                reason="Test footage is not altered or synthetic.",
            ),
            before_external_side_effect=claimed.append,
        )

    assert set(result) == {Platform.YOUTUBE_SHORTS, Platform.TIKTOK}
    assert str(result[Platform.YOUTUBE_SHORTS].share_url).startswith(
        "https://youtube.com/shorts/mock-"
    )
    assert result[Platform.TIKTOK].visibility == "SELF_ONLY"
    assert result[Platform.TIKTOK].share_url is None
    assert claimed == [Platform.YOUTUBE_SHORTS, Platform.TIKTOK]


@pytest.mark.asyncio
async def test_youtube_dispatch_requires_a_per_run_disclosure() -> None:
    settings = Settings(mock_mode=True, _env_file=None)
    asset = RenderedAsset(
        provider=RenderProvider.REMOTION,
        render_id="render-disclosure",
        output_path="runs/render-disclosure/video.mp4",
    )
    metadata = OptimizedMetadata(
        platform=Platform.YOUTUBE_SHORTS,
        title="Grounded tennis analysis",
        caption="Watch how the point develops.",
    )

    async with PublishingService(settings=settings) as service:
        with pytest.raises(ValueError, match="per-run disclosure"):
            await service.dispatch_to_platforms(
                asset=asset,
                metadata=metadata,
                platforms=[Platform.YOUTUBE_SHORTS],
            )


@pytest.mark.asyncio
async def test_no_shorts_marker_is_added_to_the_title() -> None:
    """Since 15 Oct 2024 a Short is classified by aspect ratio and duration.

    This replaces a test that asserted a #Shorts marker was added. It could not
    actually see the branch it covered: it built metadata with no hashtags and
    asserted on the title and description joined together, so a marker landing
    in either satisfied it. In production every YouTube hashtag list already
    ended with #shorts, so the title branch was unreachable.
    """

    metadata = OptimizedMetadata(
        platform=Platform.YOUTUBE_SHORTS,
        title="Alcaraz return winner",
        caption="Clean baseline timing.",
    )
    publisher = YouTubeShortsPublisher(settings=Settings(mock_mode=True, _env_file=None))

    title, description = publisher._ensure_shorts_marker(metadata)
    await publisher.aclose()

    assert title == "Alcaraz return winner"
    assert "#shorts" not in description.lower()


@pytest.mark.asyncio
async def test_tiktok_publisher_rejects_caption_over_limit() -> None:
    metadata = OptimizedMetadata(
        platform=Platform.TIKTOK,
        title="Alcaraz return winner",
        caption="x" * 2200,
        hashtags=["#overflow"],
    )
    publisher = TikTokPublisher(settings=Settings(mock_mode=True, _env_file=None))

    with pytest.raises(ValueError, match="2,200"):
        await publisher.publish_video(
            video_path="runs/render-1/render-1.mp4",
            metadata=metadata,
        )

    await publisher.aclose()


@pytest.mark.asyncio
async def test_youtube_description_separates_copy_hashtags_and_credit() -> None:
    metadata = OptimizedMetadata(
        platform=Platform.YOUTUBE_SHORTS,
        title="When Alcaraz ended the Nadal era",
        caption=(
            "Alcaraz beats Nadal at the Madrid Open.\n"
            "From three games in 2021 to dethroning him in 2022."
        ),
        hashtags=["#Alcaraz", "#Nadal", "#tennis", "#MadridOpen", "#shorts"],
        source_credit="Source: @example_creator_a on TikTok",
    )
    publisher = YouTubeShortsPublisher(settings=Settings(mock_mode=True, _env_file=None))

    _title, description = publisher._ensure_shorts_marker(metadata)
    await publisher.aclose()

    assert description == (
        "Alcaraz beats Nadal at the Madrid Open.\n"
        "From three games in 2021 to dethroning him in 2022.\n"
        "\n"
        "#Alcaraz #Nadal #tennis #MadridOpen #shorts\n"
        "Source: @example_creator_a on TikTok"
    )


@pytest.mark.asyncio
async def test_youtube_description_keeps_grant_credit_beside_source_credit() -> None:
    metadata = OptimizedMetadata(
        platform=Platform.YOUTUBE_SHORTS,
        title="Alcaraz return winner #shorts",
        caption="Clean baseline timing.",
        hashtags=["#tennis"],
        source_credit="Source: @example_creator_b on YouTube",
        attribution="Clip via @example_creator_b",
    )
    publisher = YouTubeShortsPublisher(settings=Settings(mock_mode=True, _env_file=None))

    _title, description = publisher._ensure_shorts_marker(metadata)
    await publisher.aclose()

    # The grant credit is a licence condition; the source line is a courtesy.
    # Neither replaces the other.
    assert description.endswith(
        "#tennis\nSource: @example_creator_b on YouTube\nClip via @example_creator_b"
    )


@pytest.mark.asyncio
async def test_tiktok_caption_puts_hashtags_below_the_hook() -> None:
    metadata = OptimizedMetadata(
        platform=Platform.TIKTOK,
        title="Alcaraz return winner",
        caption="Timing or movement - which won this point?",
        hashtags=["#alcaraz", "#tennis", "#tennistok", "#fyp", "#foryou"],
    )
    publisher = TikTokPublisher(settings=Settings(mock_mode=True, _env_file=None))

    caption = publisher._build_caption(metadata)
    await publisher.aclose()

    assert caption == (
        "Timing or movement - which won this point?\n"
        "\n"
        "#alcaraz #tennis #tennistok #fyp #foryou"
    )


@pytest.mark.asyncio
async def test_tiktok_publisher_counts_astral_characters_as_two_utf16_units() -> None:
    metadata = OptimizedMetadata(
        platform=Platform.TIKTOK,
        title="Alcaraz return winner",
        caption="x" * 1099 + "\U0001f3be" * 551,
    )
    publisher = TikTokPublisher(settings=Settings(mock_mode=True, _env_file=None))

    with pytest.raises(ValueError, match="2,200"):
        await publisher.publish_video(
            video_path="runs/render-1/render-1.mp4",
            metadata=metadata,
        )

    await publisher.aclose()
