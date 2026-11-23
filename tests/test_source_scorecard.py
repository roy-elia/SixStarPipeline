"""Source scorecards distinguish measurements from thin evidence."""

from __future__ import annotations

from datetime import datetime, timezone

from config import Settings
from models import Platform
from services.render_telemetry import RenderAccountSummary
from services.source_scorecard import build_source_scorecard
from services.youtube_performance import YouTubePerformanceSnapshot


NOW = datetime(2026, 9, 7, tzinfo=timezone.utc)


def _snapshot(
    video_id: str,
    *,
    account: str,
    views: int,
    retention: float,
    subscribers: int,
    window_hours: int = 72,
    metrics_source: str = "analytics_window",
) -> YouTubePerformanceSnapshot:
    return YouTubePerformanceSnapshot(
        video_id=video_id,
        thread_id=f"thread-{video_id}",
        source_platform=Platform.TIKTOK,
        source_key=f"tiktok:{video_id}",
        origin_account=account,
        window_hours=window_hours,
        published_at=NOW,
        fetched_at=NOW,
        views=views,
        average_view_percentage=retention,
        subscribers_gained=subscribers,
        metrics_source=metrics_source,
    )


def test_scorecard_joins_only_comparable_mature_posts_with_render_evidence() -> None:
    settings = Settings(
        mock_mode=True,
        youtube_derived_metrics_compliance_accepted=True,
        youtube_performance_min_account_posts=2,
        render_telemetry_min_account_attempts=2,
        _env_file=None,
    )
    snapshots = (
        _snapshot(
            "VideoA12345",
            account="@source-one",
            views=100,
            retention=50,
            subscribers=1,
        ),
        _snapshot(
            "VideoB12345",
            account="source-one",
            views=300,
            retention=70,
            subscribers=3,
        ),
        _snapshot(
            "VideoC12345",
            account="source-one",
            views=1000,
            retention=99,
            subscribers=9,
            window_hours=24,
        ),
        _snapshot(
            "VideoD12345",
            account="source-two",
            views=500,
            retention=80,
            subscribers=2,
            metrics_source="public_cumulative",
        ),
    )
    render_summaries = (
        RenderAccountSummary("source-one", 2, 2, 2, 1.0, 220.0),
        RenderAccountSummary("source-two", 1, 1, 0, 0.0, None),
    )

    scores = build_source_scorecard(
        snapshots,
        render_summaries,
        settings=settings,
    )

    one = next(score for score in scores if score.account == "source-one")
    two = next(score for score in scores if score.account == "source-two")
    assert one.mature_posts == 2
    assert one.subscribers_per_post == 2.0
    assert one.average_view_percentage == 65.0
    assert one.status == "ready"
    assert two.mature_posts == 0
    assert two.status == "provisional"


def test_scorecard_suppresses_ratios_without_compliance_acceptance() -> None:
    settings = Settings(
        mock_mode=True,
        youtube_derived_metrics_compliance_accepted=False,
        _env_file=None,
    )
    scores = build_source_scorecard(
        (
            _snapshot(
                "VideoE12345",
                account="source-one",
                views=100,
                retention=60,
                subscribers=2,
            ),
        ),
        (),
        settings=settings,
    )

    assert scores[0].mature_posts == 1
    assert scores[0].subscribers_per_post is None
    assert scores[0].average_view_percentage is None
    assert scores[0].derived_metrics_available is False
