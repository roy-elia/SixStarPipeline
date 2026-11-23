"""Hermetic tests for competitor metadata capture and pattern ranking."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from config import Settings
from services.competitor_intelligence import (
    ChannelProfile,
    CompetitorIntelligenceService,
    CompetitorIntelligenceStore,
    CompetitorVideo,
    QualityBar,
    build_profile,
    parse_competitor_output,
    rank_patterns,
    title_features,
)


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "mock_mode": True,
        "competitor_intelligence_enabled": True,
        "competitor_intelligence_ledger_path": tmp_path / "competitors.sqlite",
    }
    values.update(overrides)
    return Settings(**values, _env_file=None)


def _video(
    video_id: str,
    *,
    channel: str = "chan-a",
    views: int,
    title: str = "A tennis point",
    tags: tuple[str, ...] = (),
    description: str = "",
) -> CompetitorVideo:
    return CompetitorVideo(
        video_id=video_id,
        channel_id=channel,
        channel_title=channel,
        channel_followers=50_000,
        title=title,
        description=description,
        tags=tags,
        duration_seconds=30.0,
        view_count=views,
        like_count=10,
        comment_count=1,
        published_on="20260801",
    )


def test_output_parsing_keeps_tags_and_drops_unusable_rows() -> None:
    lines = [
        json.dumps(
            {
                "id": "vid1",
                "title": "Alcaraz vs Nadal 🔥",
                "description": "Wow. #tennis #Alcaraz",
                "tags": ["carlos alcaraz", "madrid open"],
                "view_count": 5000,
                "like_count": 100,
                "duration": 41.0,
                "upload_date": "20260805",
                "channel": "Rally Cuts",
                "channel_id": "chan-1",
                "channel_follower_count": 42_000,
            }
        ),
        "not json at all",
        # No view count, so it can never be normalized against its channel.
        json.dumps({"id": "vid2", "title": "x", "channel_id": "chan-1"}),
    ]
    videos = parse_competitor_output("\n".join(lines).encode(), limit=10)

    assert len(videos) == 1
    video = videos[0]
    assert video.tags == ("carlos alcaraz", "madrid open")
    assert video.channel_followers == 42_000
    assert video.comment_count is None
    # Hashtags are read out of the title and description together.
    assert video.hashtags == ("tennis", "alcaraz")


def test_title_features_name_the_choice_not_the_words() -> None:
    assert set(title_features("Alcaraz vs Nadal 🔥")) >= {"emoji", "versus"}
    assert "question" in title_features("Who wins this point?")
    assert "number" in title_features("3 shots that ended it")
    assert "length_short" in title_features("Medvedev point")
    assert "length_long" in title_features(
        "Rafael Nadal versus Carlos Alcaraz in an epic Madrid rally to remember"
    )


def test_ranking_normalizes_away_channel_size() -> None:
    """A big channel's ordinary video must not outrank a small one's hit.

    Ranking on raw views just re-discovers which channels are large, which is
    both true and useless - it is not a fact about the title.
    """

    videos = [
        # A large channel where every video does ~100k. Nothing exceptional.
        *[
            _video(f"big{index}", channel="big", views=100_000, tags=("boilerplate",))
            for index in range(6)
        ],
        # A small channel: eight ordinary videos and three genuine breakouts.
        *[
            _video(f"small{index}", channel="small", views=1_000, tags=("boilerplate",))
            for index in range(8)
        ],
        *[
            _video(
                f"smallhit{index}",
                channel="small",
                views=20_000,
                tags=("boilerplate", "breakout"),
            )
            for index in range(3)
        ],
    ]

    ranked = {score.pattern: score for score in rank_patterns(videos)}

    # The breakout tag is on videos with a fraction of the big channel's views,
    # and still wins, because 20x its own channel's median is the real signal.
    assert ranked["breakout"].median_outperformance == pytest.approx(20.0)
    # "boilerplate" is on every video of the big channel and 8 of 11 of the
    # small one, so it is dropped as channel furniture rather than a choice.
    assert "boilerplate" not in ranked


def test_channel_boilerplate_is_excluded_from_the_ranking() -> None:
    """A tag on every video cannot explain why one of them beat the others.

    Measured against a real channel, 25 of 25 videos carried the same eighteen
    tags. Each scored exactly 1.00x and together they filled the whole report.
    """

    videos = [
        *[
            _video(
                f"v{index}",
                channel="chan",
                views=1_000,
                tags=("every video has this", "occasional"),
            )
            for index in range(3)
        ],
        *[
            _video(f"w{index}", channel="chan", views=1_000, tags=("every video has this",))
            for index in range(7)
        ],
    ]

    patterns = {score.pattern for score in rank_patterns(videos)}

    assert "occasional" in patterns
    assert "every video has this" not in patterns


def test_ranking_ignores_channels_and_patterns_with_too_little_data() -> None:
    videos = [
        # Only three videos: the median is too noisy to normalize against.
        *[_video(f"tiny{index}", channel="tiny", views=500) for index in range(3)],
        # A channel with enough videos. "common" is on five of ten, so it clears
        # both the sample floor and the boilerplate ceiling.
        *[
            _video(f"ok{index}", channel="ok", views=1_000, tags=("common",))
            for index in range(5)
        ],
        *[_video(f"bare{index}", channel="ok", views=1_000) for index in range(3)],
        # "rare" appears on only two, which is below the sample floor.
        _video("rare1", channel="ok", views=9_000, tags=("rare",)),
        _video("rare2", channel="ok", views=9_000, tags=("rare",)),
    ]

    patterns = {score.pattern for score in rank_patterns(videos)}

    assert "common" in patterns
    assert "rare" not in patterns
    assert not any(score.channels > 1 for score in rank_patterns(videos))


def test_store_reports_novelty_once_and_refreshes_counts(tmp_path: Path) -> None:
    store = CompetitorIntelligenceStore(settings=_settings(tmp_path))
    first = datetime(2026, 8, 1, tzinfo=timezone.utc)
    later = first + timedelta(days=7)

    assert store.record(_video("vid1", views=100), observed_at=first) is True
    # A second sighting is not new, but the counts it carries are fresher: a
    # video keeps earning, and its final standing is what its title is judged on.
    assert store.record(_video("vid1", views=900), observed_at=later) is False

    stored = store.videos()
    assert len(stored) == 1
    assert stored[0].view_count == 900


@pytest.mark.asyncio
async def test_capture_reports_a_failed_channel_without_losing_the_others(
    tmp_path: Path,
) -> None:
    """One dead handle must not discard every channel captured before it."""

    service = CompetitorIntelligenceService(settings=_settings(tmp_path))

    async def fake_fetch(handle: str) -> list[CompetitorVideo]:
        if handle == "gone":
            raise RuntimeError("channel not found")
        return [_video(f"{handle}-1", channel=handle, views=1_000)]

    service._fetch_channel = fake_fetch  # type: ignore[method-assign]
    summary = await service.capture(channels=["alive", "gone", "alsoalive"])

    assert summary.channels_requested == 3
    assert summary.channels_captured == 2
    assert summary.videos_new == 2
    assert summary.failures == ("gone: RuntimeError",)


def test_channel_command_refuses_a_handle_that_could_redirect_the_fetch(
    tmp_path: Path,
) -> None:
    """The handle is interpolated into a URL handed to a subprocess."""

    service = CompetitorIntelligenceService(settings=_settings(tmp_path))

    for hostile in ("../../evil", "foo/bar", "https://evil.example", "a b"):
        with pytest.raises(ValueError, match="invalid"):
            service._channel_command(hostile)

    command = service._channel_command("@TennisTV")
    assert command[-1] == "https://www.youtube.com/@TennisTV/shorts"
    assert "--skip-download" in command


def _profiled(
    handle: str,
    *,
    height: float,
    fps: float,
    duration: float,
    vertical: float = 1.0,
) -> ChannelProfile:
    return ChannelProfile(
        handle=handle,
        channel_title=handle,
        subscribers=1_000,
        videos=10,
        median_height=height,
        median_fps=fps,
        median_duration=duration,
        vertical_share=vertical,
        median_views=500,
    )


def test_quality_bar_is_read_off_the_weakest_reference() -> None:
    """Taking the strongest would hold peers to a standard a reference misses."""

    bar = QualityBar.from_references(
        [
            _profiled("example_creator_b", height=1800, fps=60, duration=28),
            _profiled("example_creator_c", height=1440, fps=60, duration=30),
        ]
    )

    assert bar.min_height == 1440
    assert bar.min_fps == 60
    assert bar.min_duration == pytest.approx(14.0)
    assert bar.max_duration == pytest.approx(60.0)


def test_audition_names_every_reason_a_channel_misses() -> None:
    bar = QualityBar.from_references(
        [_profiled("reference", height=1440, fps=60, duration=30)]
    )

    passed, failures = bar.audition(
        _profiled("longform", height=1280, fps=30, duration=100, vertical=0.5)
    )

    assert passed is False
    # All four, not just the first: a channel one fix away from qualifying is a
    # different decision from one that is a different genre entirely.
    assert len(failures) == 4
    assert any("height" in reason for reason in failures)
    assert any("fps" in reason for reason in failures)
    assert any("duration" in reason for reason in failures)
    assert any("vertical" in reason for reason in failures)

    assert bar.audition(_profiled("peer", height=1920, fps=60, duration=25))[0] is True


def test_profile_uses_medians_so_one_outlier_cannot_describe_a_channel() -> None:
    videos = [
        *[
            _video(f"plain{index}", views=1_000)
            for index in range(9)
        ],
        _video("viral", views=5_000_000),
    ]
    videos = [
        CompetitorVideo(
            **{
                **{
                    field: getattr(video, field)
                    for field in (
                        "video_id", "channel_id", "channel_title", "channel_followers",
                        "title", "description", "tags", "duration_seconds",
                        "view_count", "like_count", "comment_count", "published_on",
                    )
                },
                "width": 1080,
                "height": 1920,
                "fps": 60.0,
            }
        )
        for video in videos
    ]

    profile = build_profile("peer", videos)

    assert profile is not None
    assert profile.median_views == 1_000
    assert profile.vertical_share == 1.0
    assert build_profile("empty", []) is None
