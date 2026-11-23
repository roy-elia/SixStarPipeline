"""Hermetic tests for owned YouTube post-performance learning."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from config import Settings
from models import Platform
from services.publish_ledger import PublishLedger
from services.youtube_performance import (
    AnalyticsNotEnabledError,
    WindowMetrics,
    YouTubePerformanceService,
    YouTubePerformanceSnapshot,
    YouTubePerformanceStore,
)


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "mock_mode": False,
        "mock_scraper": True,
        "mock_strategist": True,
        "mock_renderer": True,
        "mock_telegram": True,
        "mock_optimizer": True,
        "mock_publisher": True,
        "youtube_performance_enabled": True,
        "youtube_derived_metrics_compliance_accepted": True,
        "youtube_access_token": "test-access-token",
        "publish_ledger_path": tmp_path / "publish.sqlite",
        "youtube_performance_ledger_path": tmp_path / "performance.sqlite",
        "publisher_allow_test_endpoints": True,
    }
    values.update(overrides)
    return Settings(**values, _env_file=None)


def _live_settings(tmp_path: Path, **overrides: object) -> Settings:
    """Build the deployed shape: a live publisher under the master mock flag.

    Live publishing implies a live renderer and approval service, so the mocks
    have to come off together. This mirrors the real deployment, where
    MOCK_MODE stays true while every individual service mock is false.
    """

    values: dict[str, object] = {
        "mock_mode": True,
        "mock_publisher": False,
        "mock_renderer": False,
        "mock_telegram": False,
        "telegram_bot_token": "test-bot-token",
        "telegram_chat_id": "test-chat-id",
        "telegram_allowed_user_ids": {1},
        "source_rights_confirmed": True,
        "approved_source_accounts": {"tenniscreator"},
        "youtube_performance_enabled": True,
        "youtube_access_token": "test-access-token",
        "publish_ledger_path": tmp_path / "publish.sqlite",
        "youtube_performance_ledger_path": tmp_path / "performance.sqlite",
        "publisher_allow_test_endpoints": True,
    }
    values.update(overrides)
    return Settings(**values, _env_file=None)


def _published_record(
    ledger: PublishLedger,
    *,
    thread_id: str = "thread-one",
    video_id: str = "VideoId1234",
    account: str = "tenniscreator",
    duration_seconds: float = 36.0,
) -> dict[str, object]:
    ledger.claim(
        thread_id=thread_id,
        source_platform=Platform.TIKTOK,
        source_key=f"tiktok:{thread_id}",
        destination_platform=Platform.YOUTUBE_SHORTS,
        render_id=f"render-{thread_id}",
        content_sha256=(thread_id[0] * 64),
        origin_account=account,
        source_id=f"source-{thread_id}",
        hook_text="A rally turns at full stretch",
        metadata_title="Alcaraz turns defense into attack",
        duration_seconds=duration_seconds,
    )
    ledger.mark_success(
        thread_id=thread_id,
        platform=Platform.YOUTUBE_SHORTS,
        render_id=f"render-{thread_id}",
        url=f"https://youtube.com/shorts/{video_id}",
        publication_id=video_id,
    )
    return ledger.successful_publications(
        destination_platform=Platform.YOUTUBE_SHORTS
    )[0]


@pytest.mark.asyncio
async def test_collect_due_batches_statistics_and_records_analytics(
    tmp_path: Path,
) -> None:
    settings = _live_settings(tmp_path)
    ledger = PublishLedger(settings=settings)
    record = _published_record(ledger)
    published_at = datetime.fromisoformat(str(record["updated_at"]))
    observed_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        observed_requests.append(request)
        assert request.headers["Authorization"] == "Bearer test-access-token"
        if request.url.path.endswith("/videos"):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "VideoId1234",
                            "statistics": {
                                "viewCount": "1500",
                                "likeCount": "120",
                                "commentCount": "18",
                            },
                        }
                    ]
                },
            )
        assert request.url.path.endswith("/reports")
        assert request.url.params["filters"] == "video==VideoId1234"
        return httpx.Response(
            200,
            json={
                "columnHeaders": [
                    {"name": "day"},
                    {"name": "views"},
                    {"name": "estimatedMinutesWatched"},
                    {"name": "averageViewDuration"},
                    {"name": "averageViewPercentage"},
                    {"name": "likes"},
                    {"name": "comments"},
                    {"name": "subscribersGained"},
                ],
                "rows": [["2026-07-02", 1400, 620.5, 24.8, 68.9, 115, 17, 4]],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        async with YouTubePerformanceService(
            settings=settings,
            client=client,
            publish_ledger=ledger,
        ) as service:
            summary = await service.collect_due(
                now=published_at + timedelta(hours=73)
            )

    assert summary.due == 1
    assert summary.collected == 1
    assert summary.missing == 0
    assert len(observed_requests) == 2
    snapshot = YouTubePerformanceStore(settings=settings).snapshots()[0]
    assert snapshot.window_hours == 24
    # 1400 from the analytics day series, not the 1500 channel-cumulative figure
    # the public statistics report. The cumulative number keeps climbing after
    # the window shuts, so only the windowed one compares between videos.
    assert snapshot.views == 1400
    assert snapshot.metrics_source == "analytics_window"
    assert snapshot.average_view_percentage == 68.9
    assert snapshot.subscribers_gained == 4
    assert snapshot.origin_account == "tenniscreator"


@pytest.mark.asyncio
async def test_a_window_is_still_collected_weeks_after_it_closed(
    tmp_path: Path,
) -> None:
    """Downtime must delay a measurement, never destroy it.

    The collector used to require the machine to be awake inside a fixed grace
    period; a laptop asleep across those hours lost the window permanently. Two
    of the first six real snapshots were lost exactly this way. The analytics
    day series is historical, so a late read is an accurate read.
    """

    settings = _live_settings(tmp_path)
    ledger = PublishLedger(settings=settings)
    record = _published_record(ledger)
    published_at = datetime.fromisoformat(str(record["updated_at"]))
    report_ranges: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/videos"):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": str(record["publication_id"]),
                            "statistics": {
                                "viewCount": "99999",
                                "likeCount": "500",
                                "commentCount": "40",
                            },
                        }
                    ]
                },
            )
        report_ranges.append(
            (
                request.url.params["startDate"],
                request.url.params["endDate"],
            )
        )
        return httpx.Response(
            200,
            json={
                "columnHeaders": [
                    {"name": "day"},
                    {"name": "views"},
                    {"name": "estimatedMinutesWatched"},
                    {"name": "averageViewDuration"},
                    {"name": "averageViewPercentage"},
                    {"name": "likes"},
                    {"name": "comments"},
                    {"name": "subscribersGained"},
                ],
                "rows": [["2026-07-02", 900, 300.0, 20.0, 55.0, 40, 3, 1]],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        async with YouTubePerformanceService(
            settings=settings,
            client=client,
            publish_ledger=ledger,
        ) as service:
            summary = await service.collect_due(
                now=published_at + timedelta(days=30)
            )

    assert summary.due == 2
    assert summary.collected == 2
    snapshots = {
        snapshot.window_hours: snapshot
        for snapshot in YouTubePerformanceStore(settings=settings).snapshots()
    }
    # The window's own days, not the 99,999 the channel had accumulated by now.
    assert snapshots[24].views == 900
    assert snapshots[24].average_view_percentage == 55.0
    # The publication day counts as day one. A Short earns most of its traffic
    # in the first hours, so a window that skipped that day would miss the
    # launch spike the metadata is being tuned to produce.
    publication_day = published_at.date().isoformat()
    assert {start for start, _end in report_ranges} == {publication_day}
    assert sorted(end for _start, end in report_ranges) == [
        publication_day,
        (published_at.date() + timedelta(days=2)).isoformat(),
    ]


@pytest.mark.asyncio
async def test_analytics_averages_are_weighted_by_each_day_views(
    tmp_path: Path,
) -> None:
    """A two-view tail day must not count as much as a nine-hundred-view day.

    Short-form view curves decay hard, and the quiet tail days carry the wild
    retention percentages - one real day in this channel's history reads 127%.
    An unweighted mean would let those days dominate the number.
    """

    settings = _live_settings(tmp_path)
    ledger = PublishLedger(settings=settings)
    record = _published_record(ledger)
    published_at = datetime.fromisoformat(str(record["updated_at"]))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/videos"):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": str(record["publication_id"]),
                            "statistics": {
                                "viewCount": "1000",
                                "likeCount": "10",
                                "commentCount": "1",
                            },
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "columnHeaders": [
                    {"name": "day"},
                    {"name": "views"},
                    {"name": "estimatedMinutesWatched"},
                    {"name": "averageViewDuration"},
                    {"name": "averageViewPercentage"},
                    {"name": "likes"},
                    {"name": "comments"},
                    {"name": "subscribersGained"},
                ],
                "rows": [
                    ["2026-07-02", 900, 300.0, 20.0, 50.0, 40, 3, 1],
                    ["2026-07-03", 100, 40.0, 30.0, 150.0, 5, 0, 0],
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        async with YouTubePerformanceService(
            settings=settings,
            client=client,
            publish_ledger=ledger,
        ) as service:
            await service.collect_due(now=published_at + timedelta(days=30))

    snapshot = {
        item.window_hours: item
        for item in YouTubePerformanceStore(settings=settings).snapshots()
    }[24]
    assert snapshot.views == 1000
    assert snapshot.likes == 45
    # (900*50 + 100*150) / 1000 == 60, not the unweighted mean of 100.
    assert snapshot.average_view_percentage == pytest.approx(60.0)


@pytest.mark.asyncio
async def test_a_day_with_more_unlikes_than_likes_is_still_collected(
    tmp_path: Path,
) -> None:
    """YouTube reports daily likes net of unlikes, so a day can read negative.

    Measured on the production channel 2026-10-15: one such day failed every
    collection pass with "likes must not be negative".
    """

    settings = _live_settings(tmp_path)
    ledger = PublishLedger(settings=settings)
    record = _published_record(ledger)
    published_at = datetime.fromisoformat(str(record["updated_at"]))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/videos"):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": str(record["publication_id"]),
                            "statistics": {
                                "viewCount": "300",
                                "likeCount": "4",
                                "commentCount": "0",
                            },
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "columnHeaders": [
                    {"name": "day"},
                    {"name": "views"},
                    {"name": "estimatedMinutesWatched"},
                    {"name": "averageViewDuration"},
                    {"name": "averageViewPercentage"},
                    {"name": "likes"},
                    {"name": "comments"},
                    {"name": "subscribersGained"},
                ],
                "rows": [
                    ["2026-07-02", 250, 80.0, 20.0, 50.0, 6, 1, 0],
                    ["2026-07-03", 50, 10.0, 12.0, 40.0, -2, -1, 0],
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        async with YouTubePerformanceService(
            settings=settings,
            client=client,
            publish_ledger=ledger,
        ) as service:
            summary = await service.collect_due(now=published_at + timedelta(days=30))

    assert summary.collected > 0
    snapshot = {
        item.window_hours: item
        for item in YouTubePerformanceStore(settings=settings).snapshots()
    }[24]
    assert snapshot.likes == 4
    assert snapshot.comments == 0


@pytest.mark.asyncio
async def test_a_disabled_analytics_api_is_raised_not_degraded(
    tmp_path: Path,
) -> None:
    """A project-wide outage must not masquerade as a per-video gap.

    This is how six consecutive snapshots were written with every analytics
    column null and nobody noticed: 403 was folded into the degraded count.
    """

    settings = _live_settings(tmp_path)
    ledger = PublishLedger(settings=settings)
    record = _published_record(ledger)
    published_at = datetime.fromisoformat(str(record["updated_at"]))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/videos"):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": str(record["publication_id"]),
                            "statistics": {
                                "viewCount": "10",
                                "likeCount": "1",
                                "commentCount": "0",
                            },
                        }
                    ]
                },
            )
        return httpx.Response(
            403,
            json={
                "error": {
                    "code": 403,
                    "message": "YouTube Analytics API has not been used in project",
                    "errors": [{"reason": "accessNotConfigured"}],
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        async with YouTubePerformanceService(
            settings=settings,
            client=client,
            publish_ledger=ledger,
        ) as service:
            with pytest.raises(AnalyticsNotEnabledError):
                await service.collect_due(now=published_at + timedelta(days=30))


def test_repair_restates_counts_and_leaves_settled_rows_alone(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    store = YouTubePerformanceStore(settings=settings)
    instant = datetime(2026, 7, 5, tzinfo=timezone.utc)

    def _snapshot(video_id: str, **overrides: object) -> YouTubePerformanceSnapshot:
        values: dict[str, object] = {
            "video_id": video_id,
            "thread_id": "thread",
            "source_platform": Platform.TIKTOK,
            "source_key": "tiktok:key",
            "window_hours": 24,
            "published_at": instant,
            "fetched_at": instant,
            "views": 100,
            "likes": 5,
            "comments": 1,
        }
        values.update(overrides)
        return YouTubePerformanceSnapshot(**values)

    store.record(_snapshot("BlankVideo1"))
    store.record(
        _snapshot(
            "SettledVid1",
            analytics_views=42,
            average_view_percentage=61.0,
            metrics_source="analytics_window",
        )
    )

    assert [row[0] for row in store.rows_needing_repair()] == ["BlankVideo1"]

    repair = WindowMetrics(
        views=777,
        likes=9,
        comments=2,
        estimated_minutes_watched=120.0,
        average_view_duration_seconds=18.0,
        average_view_percentage=72.5,
        subscribers_gained=3,
    )
    assert store.fill_analytics("BlankVideo1", 24, repair) is True
    # Already stated in the window's own currency, so it is not recomputed.
    assert store.fill_analytics("SettledVid1", 24, repair) is False

    repaired = {item.video_id: item for item in store.snapshots()}
    # The counts are restated too, not just the analytics columns: a cumulative
    # total sitting in a windowed column is what makes 72h read lower than 24h.
    assert repaired["BlankVideo1"].views == 777
    assert repaired["BlankVideo1"].likes == 9
    assert repaired["BlankVideo1"].average_view_percentage == 72.5
    assert repaired["BlankVideo1"].metrics_source == "analytics_window"
    assert repaired["SettledVid1"].views == 100
    assert repaired["SettledVid1"].analytics_views == 42

    # Idempotent: a second pass finds nothing left to do.
    assert store.rows_needing_repair() == []


def test_repair_candidates_respect_the_per_poll_ceiling(tmp_path: Path) -> None:
    """Repair costs one API call per row, so a backlog must drain, not burst."""

    settings = _settings(tmp_path, youtube_performance_max_items_per_poll=2)
    store = YouTubePerformanceStore(settings=settings)
    instant = datetime(2026, 7, 5, tzinfo=timezone.utc)
    for index in range(5):
        store.record(
            YouTubePerformanceSnapshot(
                video_id=f"Backlog{index:05d}",
                thread_id="thread",
                source_platform=Platform.TIKTOK,
                source_key=f"tiktok:key-{index}",
                window_hours=24,
                published_at=instant,
                fetched_at=instant,
                views=10,
            )
        )

    assert len(store.rows_needing_repair()) == 5
    assert len(store.rows_needing_repair(limit=2)) == 2


@pytest.mark.asyncio
async def test_collect_due_makes_no_request_before_an_observation_is_due(
    tmp_path: Path,
) -> None:
    # Live publisher, so the window is the only thing that can suppress the call.
    settings = _live_settings(tmp_path)
    ledger = PublishLedger(settings=settings)
    record = _published_record(ledger)
    published_at = datetime.fromisoformat(str(record["updated_at"]))

    def forbidden(_request: httpx.Request) -> httpx.Response:
        pytest.fail("collector made a network request before an observation was due")

    async with httpx.AsyncClient(transport=httpx.MockTransport(forbidden)) as client:
        async with YouTubePerformanceService(
            settings=settings,
            client=client,
            publish_ledger=ledger,
        ) as service:
            summary = await service.collect_due(
                now=published_at + timedelta(hours=12)
            )

    assert summary.due == 0
    assert summary.collected == 0


@pytest.mark.asyncio
async def test_collect_due_runs_when_only_the_master_mock_flag_is_set(
    tmp_path: Path,
) -> None:
    """A live publisher under MOCK_MODE=true still produces measurable posts.

    The collector used to gate on the bare master flag, so a deployment that
    left MOCK_MODE=true while explicitly setting MOCK_PUBLISHER=false published
    real Shorts and silently recorded nothing, permanently: an observation
    window that closes unobserved can never be reopened.
    """

    settings = _live_settings(tmp_path)
    assert settings.mock_mode is True
    assert settings.use_mock_publisher is False
    ledger = PublishLedger(settings=settings)
    record = _published_record(ledger)
    published_at = datetime.fromisoformat(str(record["updated_at"]))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/videos"):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": str(record["publication_id"]),
                            "statistics": {
                                "viewCount": "1200",
                                "likeCount": "84",
                                "commentCount": "7",
                            },
                        }
                    ]
                },
            )
        assert request.url.path.endswith("/reports")
        return httpx.Response(
            200,
            json={
                "columnHeaders": [
                    {"name": "day"},
                    {"name": "views"},
                    {"name": "estimatedMinutesWatched"},
                    {"name": "averageViewDuration"},
                    {"name": "averageViewPercentage"},
                    {"name": "likes"},
                    {"name": "comments"},
                    {"name": "subscribersGained"},
                ],
                "rows": [["2026-07-02", 1150, 410.0, 21.4, 61.2, 80, 6, 2]],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        async with YouTubePerformanceService(
            settings=settings,
            client=client,
            publish_ledger=ledger,
        ) as service:
            summary = await service.collect_due(
                now=published_at + timedelta(hours=73)
            )

    assert summary.due == 1
    assert summary.collected == 1


@pytest.mark.asyncio
async def test_collect_due_stays_silent_when_the_publisher_is_mocked(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    assert settings.use_mock_publisher is True
    ledger = PublishLedger(settings=settings)
    record = _published_record(ledger)
    published_at = datetime.fromisoformat(str(record["updated_at"]))

    def forbidden(_request: httpx.Request) -> httpx.Response:
        pytest.fail("collector made a network request for a mocked publication")

    async with httpx.AsyncClient(transport=httpx.MockTransport(forbidden)) as client:
        async with YouTubePerformanceService(
            settings=settings,
            client=client,
            publish_ledger=ledger,
        ) as service:
            summary = await service.collect_due(
                now=published_at + timedelta(hours=73)
            )

    assert summary.due == 0
    assert summary.collected == 0


@pytest.mark.asyncio
async def test_collect_due_recovers_a_window_the_poll_cadence_missed(
    tmp_path: Path,
) -> None:
    """A poll that arrives after the window closed still records the observation.

    The collector only runs when the supervisor cycles, and cycling is bursty:
    two days passed between cycles on 9-11 August 2026, which silently cost the
    72-hour observation of a real published Short. A window nobody polled is
    worth recording late; the snapshot carries its own age, so lateness stays
    visible rather than being disguised as an on-time reading.
    """

    settings = _live_settings(tmp_path)
    ledger = PublishLedger(settings=settings)
    record = _published_record(ledger)
    published_at = datetime.fromisoformat(str(record["updated_at"]))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/videos"):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "VideoId1234",
                            "statistics": {
                                "viewCount": "2335",
                                "likeCount": "29",
                                "commentCount": "3",
                            },
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "columnHeaders": [
                    {"name": "views"},
                    {"name": "estimatedMinutesWatched"},
                    {"name": "averageViewDuration"},
                    {"name": "averageViewPercentage"},
                    {"name": "likes"},
                    {"name": "comments"},
                    {"name": "subscribersGained"},
                ],
                "rows": [[2300, 900.0, 23.4, 61.0, 29, 3, 5]],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        async with YouTubePerformanceService(
            settings=settings,
            client=client,
            publish_ledger=ledger,
        ) as service:
            summary = await service.collect_due(
                now=published_at + timedelta(hours=118)
            )

    # The 24-hour window is long past its own bound by now and stays abandoned;
    # only the 72-hour reading is still close enough to mean what it says.
    assert summary.due == 1
    assert summary.collected == 1
    store = YouTubePerformanceStore(settings=settings)
    recovered = store.snapshots()
    # The 24-hour window, recovered long after a bound would have discarded it.
    # Not the 72-hour one: at +118h its days have not settled yet, and reading
    # an unsettled window locks an under-reported number into an immutable row.
    assert [snapshot.window_hours for snapshot in recovered] == [24]
    assert recovered[0].observed_age_hours == pytest.approx(118.0, abs=0.1)


@pytest.mark.asyncio
async def test_a_window_is_never_abandoned_for_being_late(tmp_path: Path) -> None:
    """A late reading used to be a worse reading. With the day series it is not.

    This replaces a test that abandoned a window past a lateness bound. That
    bound was right while the numbers came from cumulative public statistics,
    where a reading taken days late describes a different span than the one it
    is labelled with. Windowed metrics now come from the Analytics day series,
    which is historical, so the window's own days come back whenever they are
    asked for and lateness costs nothing.
    """

    settings = _live_settings(tmp_path)
    ledger = PublishLedger(settings=settings)
    record = _published_record(ledger)
    published_at = datetime.fromisoformat(str(record["updated_at"]))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/videos"):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": str(record["publication_id"]),
                            "statistics": {
                                "viewCount": "50000",
                                "likeCount": "900",
                                "commentCount": "40",
                            },
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "columnHeaders": [
                    {"name": "day"},
                    {"name": "views"},
                    {"name": "estimatedMinutesWatched"},
                    {"name": "averageViewDuration"},
                    {"name": "averageViewPercentage"},
                    {"name": "likes"},
                    {"name": "comments"},
                    {"name": "subscribersGained"},
                ],
                "rows": [["2026-07-02", 800, 260.0, 19.0, 52.0, 30, 2, 1]],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        async with YouTubePerformanceService(
            settings=settings,
            client=client,
            publish_ledger=ledger,
        ) as service:
            summary = await service.collect_due(now=published_at + timedelta(days=60))

    assert summary.due == 2
    assert summary.collected == 2
    stored = YouTubePerformanceStore(settings=settings).snapshots()
    # 800 from the window's own day, not the 50,000 the channel has since.
    assert all(snapshot.views == 800 for snapshot in stored)


def test_scoring_does_not_reward_a_snapshot_for_being_collected_late(
    tmp_path: Path,
) -> None:
    """Rank by accumulation rate, so poll timing cannot outrank real performance.

    Raw views only ever grow, so widening the collection window would otherwise
    hand the top rank to whichever post the scheduler happened to read latest.
    """

    settings = _settings(tmp_path, youtube_performance_min_account_posts=2)
    store = YouTubePerformanceStore(settings=settings)
    instant = datetime(2026, 7, 1, tzinfo=timezone.utc)
    # "punctual" accumulated 6000 views in 72h; "late" only 6500 in 120h, a
    # materially worse rate that raw totals would have ranked higher.
    samples = (
        ("VideoA12345", "punctual", 6000, 400, 72),
        ("VideoB12345", "late", 6500, 400, 120),
        ("VideoC12345", "punctual", 5800, 380, 73),
        ("VideoD12345", "late", 5400, 330, 118),
    )
    for index, (video_id, account, views, likes, age_hours) in enumerate(samples):
        store.record(
            YouTubePerformanceSnapshot(
                video_id=video_id,
                thread_id=f"thread-{index}",
                source_platform=Platform.TIKTOK,
                source_key=f"tiktok:{index}",
                origin_account=account,
                source_id=f"source-{index}",
                hook_text="Grounded hook",
                metadata_title="A concise tennis title",
                duration_seconds=36.0,
                window_hours=72,
                published_at=instant,
                fetched_at=instant + timedelta(hours=age_hours),
                views=views,
                likes=likes,
                comments=2,
                analytics_views=views,
                estimated_minutes_watched=100.0,
                average_view_duration_seconds=24.0,
                average_view_percentage=60.0,
                subscribers_gained=2,
                metrics_source="analytics_window",
            )
        )

    scores = store.account_scores()
    assert scores["punctual"] > scores["late"]


def test_mature_snapshots_generate_capped_account_learning(tmp_path: Path) -> None:
    settings = _settings(tmp_path, youtube_performance_min_account_posts=2)
    store = YouTubePerformanceStore(settings=settings)
    instant = datetime(2026, 7, 1, tzinfo=timezone.utc)
    samples = (
        ("VideoA12345", "strong", 9000, 700, 65.0, 8, 35.0),
        ("VideoB12345", "strong", 7000, 500, 58.0, 5, 37.0),
        ("VideoC12345", "weak", 500, 12, 20.0, 0, 44.0),
        ("VideoD12345", "weak", 700, 16, 24.0, 0, 42.0),
    )
    for index, (video_id, account, views, likes, retention, subs, duration) in enumerate(
        samples
    ):
        store.record(
            YouTubePerformanceSnapshot(
                video_id=video_id,
                thread_id=f"thread-{index}",
                source_platform=Platform.TIKTOK,
                source_key=f"tiktok:{index}",
                origin_account=account,
                source_id=f"source-{index}",
                hook_text="Grounded hook",
                metadata_title="A concise tennis title",
                duration_seconds=duration,
                window_hours=72,
                published_at=instant,
                fetched_at=instant + timedelta(hours=72),
                views=views,
                likes=likes,
                comments=index,
                analytics_views=views,
                estimated_minutes_watched=100.0,
                average_view_duration_seconds=24.0,
                average_view_percentage=retention,
                subscribers_gained=subs,
                metrics_source="analytics_window",
            )
        )

    scores = store.account_scores()
    assert 0 < scores["strong"] <= 4
    assert -4 <= scores["weak"] < 0
    instructions = store.learned_instructions()
    assert any("seconds" in instruction for instruction in instructions)
    assert any("title words" in instruction for instruction in instructions)


def test_account_learning_waits_for_each_source_to_reach_the_sample_floor(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    store = YouTubePerformanceStore(settings=settings)
    instant = datetime(2026, 7, 1, tzinfo=timezone.utc)
    for index in range(4):
        store.record(
            YouTubePerformanceSnapshot(
                video_id=f"Video{index}12345",
                thread_id=f"thread-{index}",
                source_platform=Platform.TIKTOK,
                source_key=f"tiktok:{index}",
                origin_account="source-one" if index < 2 else "source-two",
                window_hours=72,
                published_at=instant,
                fetched_at=instant + timedelta(hours=72),
                views=1000 + index,
                average_view_percentage=60.0,
                subscribers_gained=1,
                metrics_source="analytics_window",
            )
        )

    assert store.account_scores() == {}


def test_a_column_from_another_branch_does_not_make_rows_unreadable(
    tmp_path: Path,
) -> None:
    """A ledger is shared state; a reader must not fail over a column it ignores.

    On 2026-08-12 another worktree running against this same private file left a
    `metrics_source` column behind. That column has since been merged and is
    part of the schema, so this now injects a still-foreign one - the point is
    the tolerance, not the specific name. The snapshot schema forbids extras, so every
    row became unreadable, the strategist raised on each cycle, and the only
    publishing route stopped for a day.
    """

    import sqlite3

    settings = _settings(tmp_path)
    store = YouTubePerformanceStore(settings=settings)
    instant = datetime(2026, 8, 1, tzinfo=timezone.utc)
    store.record(
        YouTubePerformanceSnapshot(
            video_id="VideoZ12345",
            thread_id="thread-z",
            source_platform=Platform.TIKTOK,
            source_key="tiktok:z",
            origin_account="creator",
            source_id="source-z",
            hook_text="Grounded hook",
            metadata_title="A concise tennis title",
            duration_seconds=36.0,
            window_hours=72,
            published_at=instant,
            fetched_at=instant + timedelta(hours=72),
            views=1000,
            likes=50,
            comments=3,
        )
    )
    with sqlite3.connect(store.path) as connection:
        connection.execute(
            "ALTER TABLE youtube_performance_snapshots "
            "ADD COLUMN some_future_branch_column TEXT DEFAULT 'x'"
        )

    recovered = YouTubePerformanceStore(settings=settings).snapshots()

    assert [snapshot.video_id for snapshot in recovered] == ["VideoZ12345"]


def test_subscribe_cue_measurement_waits_for_minimum_then_reports_lift(
    tmp_path: Path,
) -> None:
    rollout = datetime(2026, 8, 17, tzinfo=timezone.utc)
    settings = _settings(
        tmp_path,
        youtube_subscribe_cue_enabled_at=rollout,
        youtube_subscribe_cue_minimum_posts=3,
    )
    store = YouTubePerformanceStore(settings=settings)

    def record(index: int, *, after: bool, subscribers: int) -> None:
        published_at = rollout + timedelta(days=1 if after else -1, minutes=index)
        store.record(
            YouTubePerformanceSnapshot(
                video_id=f"VideoCue{index:04d}",
                thread_id=f"cue-{index}",
                source_platform=Platform.TIKTOK,
                source_key=f"tiktok:cue-{index}",
                origin_account="creator",
                source_id=f"source-{index}",
                window_hours=72,
                published_at=published_at,
                fetched_at=published_at + timedelta(hours=72),
                views=1_000,
                subscribers_gained=subscribers,
                metrics_source="analytics_window",
            )
        )

    record(1, after=False, subscribers=1)
    record(2, after=True, subscribers=2)
    collecting = store.subscribe_cue_measurement()
    assert collecting.status == "collecting"
    assert collecting.relative_lift is None

    record(3, after=True, subscribers=2)
    record(4, after=True, subscribers=2)
    ready = store.subscribe_cue_measurement()

    assert ready.status == "ready"
    assert ready.after_posts == 3
    assert ready.before_conversion_rate == 0.001
    assert ready.after_conversion_rate == 0.002
    assert ready.relative_lift == 1.0
    assert ready.derived_metrics_label == (
        "Independently calculated; not supplied by YouTube."
    )


def test_derived_performance_outputs_are_blocked_until_compliance_acceptance(
    tmp_path: Path,
) -> None:
    settings = _settings(
        tmp_path,
        youtube_derived_metrics_compliance_accepted=False,
    )
    store = YouTubePerformanceStore(settings=settings)

    assert store.subscribe_cue_measurement().status == "compliance_blocked"
    assert store.account_scores() == {}
    assert store.learned_instructions() == ()
