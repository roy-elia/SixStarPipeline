"""Collector, discovery, quota, and config tests. No network: httpx.MockTransport."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from metadata_engine import collector, discovery, limits
from metadata_engine.settings import ConfigError, EngineConfig, load_config
from metadata_engine.store import Store
from metadata_engine.youtube_api import (
    QuotaExhausted,
    QuotaMeter,
    YouTubeClient,
    parse_duration,
)

NOW = datetime(2026, 10, 15, 18, 0, tzinfo=UTC)


def _video(video_id: str, *, days_old: float, duration: str, views: int) -> dict:
    return {
        "id": video_id,
        "snippet": {
            "channelId": "UCaaa",
            "title": f"Alcaraz shot {video_id}",
            "description": "line one\n#tennis #alcaraz",
            "tags": ["tennis", "alcaraz"],
            "publishedAt": (NOW - timedelta(days=days_old)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
        "contentDetails": {"duration": duration},
        "statistics": {"viewCount": str(views), "likeCount": "10", "commentCount": "2"},
    }


VIDEOS = {
    "young1": _video("young1", days_old=3, duration="PT45S", views=1000),
    "old1": _video("old1", days_old=60, duration="PT2M30S", views=5000),
    "long1": _video("long1", days_old=10, duration="PT12M", views=300),
}


class FakeYouTube:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path.rsplit("/", 1)[-1]
        params = request.url.params
        if path == "channels":
            assert params["forHandle"] == "@example_creator_q"
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "UCaaa",
                            "snippet": {"title": "Tennis Clips"},
                            "contentDetails": {"relatedPlaylists": {"uploads": "UUaaa"}},
                            "statistics": {"subscriberCount": "1200"},
                        }
                    ]
                },
            )
        if path == "playlistItems":
            return httpx.Response(
                200,
                json={"items": [{"contentDetails": {"videoId": v}} for v in VIDEOS]},
            )
        if path == "videos":
            ids = params["id"].split(",")
            return httpx.Response(200, json={"items": [VIDEOS[i] for i in ids]})
        if path == "search":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": {"videoId": "s1"}, "snippet": {"channelId": "UCnew", "channelTitle": "New"}},
                        {"id": {"videoId": "s2"}, "snippet": {"channelId": "UCaaa", "channelTitle": "Seed"}},
                    ]
                },
            )
        return httpx.Response(404)


def _client(store: Store, fake: FakeYouTube, *, budget: int = 8000, clock=lambda: NOW) -> YouTubeClient:
    meter = QuotaMeter(store=store, budget=budget, command="collect", clock=clock)
    return YouTubeClient("secret-key", meter, http=httpx.Client(transport=httpx.MockTransport(fake)))


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(tmp_path / "engine.sqlite3")


def test_parse_duration() -> None:
    assert parse_duration("PT45S") == 45
    assert parse_duration("PT2M30S") == 150
    assert parse_duration("PT1H0M1S") == 3601
    assert parse_duration("P1DT1S") == 86_401
    assert parse_duration("P0D") == 0
    assert parse_duration("garbage") is None


def test_tags_field_length_counts_commas_and_quoted_spaces() -> None:
    # "Foo-Baz" is 7, "Foo Baz" counts as 9, plus one comma.
    assert limits.tags_field_length(["Foo-Baz", "Foo Baz"]) == 17
    assert limits.tags_field_length([]) == 0


def test_collect_stores_videos_flags_shorts_and_logs_quota(store: Store) -> None:
    fake = FakeYouTube()
    config = EngineConfig(channels=["@example_creator_q"])
    summary = collector.collect(config, store, _client(store, fake), clock=lambda: NOW)

    assert summary.videos_new == 3
    assert summary.stopped_reason is None
    by_id = {video.video_id: video for video in store.videos()}
    assert by_id["young1"].is_short and by_id["old1"].is_short
    assert not by_id["long1"].is_short  # 12 minutes is over the 180 s default
    # channels + playlistItems + one videos.list batch = 3 units
    assert store.quota_used_on("2026-10-15") == 3
    # The key is sent as a header, never in the URL.
    for request in fake.requests:
        assert "secret-key" not in str(request.url)
        assert request.headers["X-Goog-Api-Key"] == "secret-key"


def test_second_collect_refetches_only_young_videos(store: Store) -> None:
    fake = FakeYouTube()
    config = EngineConfig(channels=["@example_creator_q"])
    collector.collect(config, store, _client(store, fake), clock=lambda: NOW)
    fake.requests.clear()

    later = NOW + timedelta(days=1)
    summary = collector.collect(config, store, _client(store, fake, clock=lambda: later), clock=lambda: later)

    assert summary.videos_skipped_old == 1
    assert summary.videos_refreshed == 2
    paths = [request.url.path for request in fake.requests]
    assert not any(path.endswith("/channels") for path in paths)  # cached
    video_request = next(r for r in fake.requests if r.url.path.endswith("/videos"))
    assert "old1" not in video_request.url.params["id"]


def test_collect_stops_gracefully_at_budget(store: Store) -> None:
    fake = FakeYouTube()
    config = EngineConfig(channels=["@example_creator_q"])
    summary = collector.collect(config, store, _client(store, fake, budget=2), clock=lambda: NOW)

    assert summary.stopped_reason is not None
    assert "budget" in summary.stopped_reason
    assert store.quota_used_on("2026-10-15") == 2
    assert not any(r.url.path.endswith("/videos") for r in fake.requests)


def test_quota_meter_counts_the_pacific_day(store: Store) -> None:
    # 06:00 UTC on the 16th is still the 15th in Los Angeles.
    early = datetime(2026, 10, 16, 6, 0, tzinfo=UTC)
    meter = QuotaMeter(store=store, budget=1, command="collect", clock=lambda: early)
    meter.charge("videos.list")
    assert store.quota_used_on("2026-10-15") == 1
    with pytest.raises(QuotaExhausted):
        meter.charge("videos.list")


def test_discover_proposes_candidates_and_respects_weekly_cap(store: Store) -> None:
    fake = FakeYouTube()
    store.upsert_channel(
        channel_id="UCaaa", seed="@example_creator_q", title="Seed", uploads_playlist_id="UUaaa",
        subscriber_count=None, now=NOW,
    )
    config = EngineConfig(channels=["@example_creator_q"])
    config.discovery.enabled = True
    config.discovery.queries = ["q1", "q2", "q3"]
    config.discovery.max_queries_per_week = 2

    summary = discovery.discover(config, store, _client(store, fake), clock=lambda: NOW)

    assert summary.queries_run == ["q1", "q2"]
    assert summary.queries_skipped == ["q3"]
    assert summary.new_candidates == 1
    assert [row["channel_id"] for row in store.candidates()] == ["UCnew"]
    assert store.candidates()[0]["hits"] == 2
    # Seeds are untouched: discovery never writes to the config.
    assert config.channels == ["@example_creator_q"]
    # The cap holds for the rest of the week.
    again = discovery.discover(config, store, _client(store, fake), clock=lambda: NOW)
    assert again.queries_run == []


def test_config_rejects_unknown_keys(tmp_path: Path) -> None:
    path = tmp_path / "sources.yaml"
    path.write_text("channels: ['@a']\ncollector:\n  daily_quota_budgt: 10\n")
    with pytest.raises(ConfigError, match="daily_quota_budgt"):
        load_config(path)


def test_config_defaults_and_repo_file(tmp_path: Path) -> None:
    assert load_config(tmp_path / "missing.yaml").collector.shorts_max_seconds == 180
    shipped = load_config(Path(__file__).resolve().parents[1] / "config" / "sources.yaml")
    assert shipped.discovery.enabled is False
    assert shipped.collector.daily_quota_budget == 8000
    assert shipped.writer.model == "claude-sonnet-5-5"
    assert shipped.analyst.model == "claude-opus-5-5"
