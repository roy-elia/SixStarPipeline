"""Composing the deep weekly report from the stores."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from config import Settings
from models import Platform
from services import digest_report
from services.competitor_intelligence import CompetitorIntelligenceStore, CompetitorVideo
from services.digest_analysis import Finding
from services.digest_report import build_deep_report
from services.youtube_performance import (
    YouTubePerformanceSnapshot,
    YouTubePerformanceStore,
)

NOW = datetime(2026, 8, 18, 9, 0, tzinfo=timezone.utc)


def _settings(tmp_path) -> Settings:
    return Settings(
        mock_mode=True,
        youtube_derived_metrics_compliance_accepted=True,
        competitor_intelligence_ledger_path=tmp_path / "competitor.sqlite",
        youtube_performance_ledger_path=tmp_path / "performance.sqlite",
        publish_ledger_path=tmp_path / "publish_ledger.sqlite",
        telegram_review_registry_path=tmp_path / "reviews.sqlite",
        _env_file=None,
    )


def test_an_empty_deployment_reports_its_limits_instead_of_advice(tmp_path) -> None:
    """Saying there is not enough data is a real answer; inventing a tip is not."""

    report = build_deep_report(_settings(tmp_path), now=NOW)

    assert report.actions == ()
    assert report.videos == ()
    assert any("not enough" in gap.lower() for gap in report.gaps)


def test_report_suppresses_derived_youtube_analysis_without_acceptance(
    tmp_path,
) -> None:
    settings = _settings(tmp_path).model_copy(
        update={"youtube_derived_metrics_compliance_accepted": False}
    )
    store = YouTubePerformanceStore(settings)
    store.record(_snapshot("blocked", days_ago=1))

    report = build_deep_report(settings, now=NOW, performance_store=store)

    assert report.derived_metrics_available is False
    assert report.actions == ()
    assert report.videos[0].retention_delta is None
    assert "suppressed" in report.method_notes[0]


def _snapshot(video_id: str, *, days_ago: int) -> YouTubePerformanceSnapshot:
    published = NOW - timedelta(days=days_ago)
    return YouTubePerformanceSnapshot(
        # video_id requires >= 6 chars; pad the test's short label rather than
        # relaxing the model to fit the test.
        video_id=f"video-{video_id}",
        thread_id=f"thread-{video_id}",
        source_platform=Platform.TIKTOK,
        source_key=f"tiktok:{video_id}",
        metadata_title=f"title {video_id}",
        duration_seconds=30.0,
        window_hours=24,
        published_at=published,
        fetched_at=NOW,
        views=1000,
        average_view_percentage=55.0,
    )


def test_only_posts_inside_the_period_are_reviewed_but_baseline_uses_all_of_them(
    tmp_path: Path,
) -> None:
    """The window bounds what is shown; it must not bound what medians rest on."""

    settings = _settings(tmp_path)
    store = YouTubePerformanceStore(settings=settings)
    recent_one = _snapshot("recent1", days_ago=1)
    recent_two = _snapshot("recent2", days_ago=3)
    old = _snapshot("old", days_ago=40)
    for snapshot in (recent_one, recent_two, old):
        assert store.record(snapshot)

    report = build_deep_report(settings, now=NOW, performance_store=store)

    assert {video.video_id for video in report.videos} == {
        recent_one.video_id,
        recent_two.video_id,
    }
    assert report.baseline_posts == 3


def test_every_lever_gets_an_action_before_any_lever_gets_two() -> None:
    """A crowded-out lever is indistinguishable from one that had nothing."""

    title = [
        Finding(lever="titles", headline=f"t{i}", evidence="e", action="a", samples=6)
        for i in range(4)
    ]
    length = Finding(lever="duration", headline="d", evidence="e", action="a", samples=5)
    source = Finding(lever="sources", headline="s", evidence="e", action="a", samples=4)

    actions = digest_report._summary_actions(title, length, [source])

    assert [finding.lever for finding in actions] == ["titles", "duration", "sources"]


def test_unused_slots_are_backfilled_from_the_levers_that_have_more() -> None:
    title = [
        Finding(lever="titles", headline=f"t{i}", evidence="e", action="a", samples=6)
        for i in range(4)
    ]

    actions = digest_report._summary_actions(title, None, [])

    assert [finding.lever for finding in actions] == ["titles"] * 3


def _competitor_video(
    video_id: str,
    *,
    channel_id: str,
    channel_title: str,
    views: int = 1000,
) -> CompetitorVideo:
    return CompetitorVideo(
        video_id=video_id,
        channel_id=channel_id,
        channel_title=channel_title,
        channel_followers=1000,
        title="a title",
        description="",
        tags=(),
        duration_seconds=20.0,
        view_count=views,
        like_count=10,
        comment_count=1,
        published_on="20260801",
    )


def test_two_channels_sharing_a_title_stay_separate_in_the_report(
    tmp_path: Path,
) -> None:
    """build_profile only requires a non-empty video list, no channel minimum -
    so two videos per channel_id is enough to get a profile back for each."""

    settings = _settings(tmp_path)
    store = CompetitorIntelligenceStore(settings=settings)
    videos = [
        _competitor_video("va1", channel_id="chan-a", channel_title="Tennis Clips"),
        _competitor_video("va2", channel_id="chan-a", channel_title="Tennis Clips"),
        _competitor_video("vb1", channel_id="chan-b", channel_title="Tennis Clips"),
        _competitor_video("vb2", channel_id="chan-b", channel_title="Tennis Clips"),
    ]
    for video in videos:
        store.record(video, observed_at=NOW)

    report = build_deep_report(settings, now=NOW, competitor_store=store)

    assert len(report.channels) == 2
    assert {profile.videos for profile in report.channels} == {2, 2}
