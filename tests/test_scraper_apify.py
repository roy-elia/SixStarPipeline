"""Hermetic tests for the Apify scraper adapter."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import httpx
import pytest

from config import Settings
from models import Platform
from services.scraper import ScraperService


def _settings() -> Settings:
    return Settings(
        mock_mode=True,
        mock_scraper=False,
        scraper_provider="apify",
        youtube_discovery_provider="configured",
        scraper_api_key="apify-secret",
        apify_max_items=3,
        scraper_cache_enabled=False,
        _env_file=None,
    )


@pytest.mark.asyncio
async def test_apify_tiktok_fetch_builds_actor_run_and_parses_items() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if request.method == "POST":
            body = json.loads(request.content)
            assert body["profiles"] == ["example_creator_i"]
            assert body["resultsPerPage"] == 3
            assert request.url.params["maxItems"] == "3"
            assert request.url.params["maxTotalChargeUsd"] == "0.5"
            assert request.url.params["waitForFinish"] == "0"
            return httpx.Response(
                201,
                json={
                    "data": {
                        "id": "run-tiktok",
                        "status": "SUCCEEDED",
                        "defaultDatasetId": "dataset-tiktok",
                    }
                },
            )
        return httpx.Response(
            200,
            json=[
                {
                    "authorMeta": {"name": "example_creator_i"},
                    "videoMeta": {"downloadAddr": "https://cdn.example.com/tiktok.mp4"},
                    "duration": 36,
                    "playCount": 500_000,
                    "diggCount": 9_000,
                    "commentCount": 2_500,
                    "collectCount": 10_000,
                    "musicMeta": {"musicId": "sound-1"},
                    "text": "Alcaraz ridiculous return winner.",
                }
            ],
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = ScraperService(settings=_settings(), client=client)

    videos = await service.fetch_recent_videos("example_creator_i", Platform.TIKTOK)
    await service.aclose()

    assert len(captured) == 2
    assert "clockworks~tiktok-scraper" in str(captured[0].url)
    assert "/datasets/dataset-tiktok/items" in captured[1].url.path
    assert captured[0].headers["authorization"] == "Bearer apify-secret"
    assert len(videos) == 1
    assert videos[0].platform == Platform.TIKTOK
    assert videos[0].origin_account == "example_creator_i"
    assert str(videos[0].video_url) == "https://cdn.example.com/tiktok.mp4"
    assert videos[0].duration_seconds == 36
    assert videos[0].like_count == 9_000
    assert videos[0].engagement_score == 612_500


@pytest.mark.asyncio
async def test_apify_youtube_shorts_fetch_builds_actor_run_and_parses_items() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if request.method == "POST":
            body = json.loads(request.content)
            assert body["channels"] == ["example_creator_j"]
            assert body["maxResultsShorts"] == 3
            assert body["oldestPostDate"] == "30 days"
            assert body["sortChannelShortsBy"] == "POPULAR"
            return httpx.Response(
                201,
                json={
                    "data": {
                        "id": "run-youtube",
                        "status": "SUCCEEDED",
                        "defaultDatasetId": "dataset-youtube",
                    }
                },
            )
        return httpx.Response(
            200,
            json=[
                {
                    "channelName": "example_creator_j",
                    "url": "https://www.youtube.com/shorts/abc123",
                    "duration": "0:36",
                    "viewCount": 750_000,
                    "likeCount": 12_000,
                    "commentsCount": 1_000,
                    "id": "abc123",
                    "title": "Sinner impossible backhand pass.",
                    "text": "Generic creator credits.",
                }
            ],
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = ScraperService(settings=_settings(), client=client)

    videos = await service.fetch_recent_videos("example_creator_j", Platform.YOUTUBE_SHORTS)
    await service.aclose()

    assert len(captured) == 2
    assert "streamers~youtube-shorts-scraper" in str(captured[0].url)
    assert "/datasets/dataset-youtube/items" in captured[1].url.path
    assert len(videos) == 1
    assert videos[0].platform == Platform.YOUTUBE_SHORTS
    assert videos[0].origin_account == "example_creator_j"
    assert videos[0].duration_seconds == 36
    assert videos[0].view_count == 750_000
    assert videos[0].like_count == 12_000
    assert videos[0].raw_transcript == (
        "Sinner impossible backhand pass.\nGeneric creator credits."
    )


@pytest.mark.asyncio
async def test_tiktok_search_batches_curated_queries_into_one_actor_run() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if request.method == "POST":
            body = json.loads(request.content)
            assert body["searchQueries"] == ["tennis hot shot", "tennis match point"]
            assert body["searchSection"] == "/video"
            assert "videoSearchSorting" not in body
            assert body["shouldDownloadVideos"] is False
            return httpx.Response(
                201,
                json={
                    "data": {
                        "id": "run-search",
                        "status": "SUCCEEDED",
                        "defaultDatasetId": "dataset-search",
                    }
                },
            )
        return httpx.Response(
            200,
            json=[
                {
                    "authorMeta": {"name": "licensed_tennis"},
                    "webVideoUrl": "https://www.tiktok.com/@licensed_tennis/video/123",
                    "duration": 38,
                    "playCount": 900_000,
                    "diggCount": 30_000,
                    "commentCount": 4_000,
                    "shareCount": 8_000,
                    "collectCount": 12_000,
                    "id": "123",
                    "text": "Championship point with an impossible diving volley.",
                }
            ],
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = ScraperService(settings=_settings(), client=client)
    videos = await service.search_recent_videos(
        ["tennis hot shot", "tennis match point"],
        Platform.TIKTOK,
    )
    await service.aclose()

    assert len(captured) == 2
    assert len(videos) == 1
    assert videos[0].source_id == "123"
    assert videos[0].share_count == 8_000


@pytest.mark.asyncio
async def test_profile_batch_uses_one_actor_run_for_multiple_channels() -> None:
    post_bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            post_bodies.append(json.loads(request.content))
            return httpx.Response(
                201,
                json={
                    "data": {
                        "id": "run-batch",
                        "status": "SUCCEEDED",
                        "defaultDatasetId": "dataset-batch",
                    }
                },
            )
        return httpx.Response(200, json=[])

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = ScraperService(settings=_settings(), client=client)
    await service.fetch_recent_profiles(
        ["example_creator_i", "example_creator_j"],
        Platform.YOUTUBE_SHORTS,
    )
    await service.aclose()

    assert len(post_bodies) == 1
    assert post_bodies[0]["channels"] == ["example_creator_i", "example_creator_j"]
    assert post_bodies[0]["maxResultsShorts"] == 2


@pytest.mark.asyncio
async def test_timed_out_actor_salvages_its_bounded_partial_dataset() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(
                201,
                json={
                    "data": {
                        "id": "run-partial",
                        "status": "TIMED-OUT",
                        "defaultDatasetId": "dataset-partial",
                    }
                },
            )
        return httpx.Response(
            200,
            json=[
                {
                    "channelName": "Example Creator AEP",
                    "url": "https://www.youtube.com/shorts/partial",
                    "duration": "0:36",
                    "viewCount": 750_000,
                    "likes": 12_000,
                    "commentsCount": 1_000,
                    "id": "partial",
                    "title": "Sinner impossible backhand pass.",
                }
            ],
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = ScraperService(settings=_settings(), client=client)

    videos = await service.fetch_recent_videos("example_creator_d", Platform.YOUTUBE_SHORTS)
    await service.aclose()

    assert [video.source_id for video in videos] == ["partial"]


@pytest.mark.asyncio
async def test_ambiguous_actor_start_timeout_is_not_retried() -> None:
    call_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        raise httpx.ReadTimeout("ambiguous start timeout", request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = ScraperService(settings=_settings(), client=client)
    with pytest.raises(httpx.ReadTimeout):
        await service.fetch_recent_videos("example_creator_i", Platform.TIKTOK)
    await service.aclose()

    assert call_count == 1


@pytest.mark.asyncio
async def test_actor_poll_recovers_after_transient_transport_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ScraperService(settings=_settings())
    request = httpx.Request("GET", "https://api.apify.com/v2/actor-runs/run-1")
    responses: list[dict] = [
        {"id": "run-1", "status": "SUCCEEDED", "defaultDatasetId": "dataset-1"}
    ]

    async def fetch_run(_run_id: str, *, wait_seconds: int) -> dict:
        if not getattr(fetch_run, "failed_once", False):
            fetch_run.failed_once = True
            raise httpx.ReadTimeout("temporary disconnect", request=request)
        assert wait_seconds > 0
        return responses.pop()

    sleep = AsyncMock()
    monkeypatch.setattr(service, "_fetch_apify_run", fetch_run)
    monkeypatch.setattr("services.scraper.asyncio.sleep", sleep)

    result = await service._wait_for_apify_run({"id": "run-1", "status": "RUNNING"})
    await service.aclose()

    assert result["status"] == "SUCCEEDED"
    sleep.assert_awaited_once()
