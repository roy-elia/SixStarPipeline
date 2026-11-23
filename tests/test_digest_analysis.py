"""Measured rules behind the weekly digest's advice."""

from __future__ import annotations

from datetime import datetime, timezone

from models import Platform
from services.competitor_intelligence import CompetitorVideo, PatternScore
from services.digest_analysis import (
    MAX_REPORTED_TRENDS,
    display_name,
    duration_finding,
    hook_findings,
    source_findings,
    title_pattern_findings,
    trend_findings,
    within_channel_ratios,
)
from services.youtube_performance import YouTubePerformanceSnapshot


def _video(video_id: str, channel: str, views: int, **kwargs) -> CompetitorVideo:
    return CompetitorVideo(
        video_id=video_id,
        channel_id=channel,
        channel_title=channel,
        channel_followers=1000,
        title=kwargs.get("title", "a title"),
        description=kwargs.get("description", ""),
        tags=kwargs.get("tags", ()),
        duration_seconds=kwargs.get("duration_seconds", 20.0),
        view_count=views,
        like_count=10,
        comment_count=1,
        published_on=kwargs.get("published_on", "20260801"),
    )


def test_ratio_is_views_over_the_channels_own_median() -> None:
    videos = [_video(f"v{i}", "c1", views) for i, views in enumerate((10, 20, 30, 40, 50))]

    ratios = within_channel_ratios(videos)

    # Median of the five is 30: v2 sits exactly on it, and v4's 50 views run 1.67x.
    assert ratios["v2"] == 1.0
    assert ratios["v4"] == 50 / 30


def test_a_channel_too_small_to_have_a_median_is_excluded() -> None:
    """Four videos cannot establish what normal looks like for a channel."""

    videos = [_video(f"v{i}", "small", 100) for i in range(4)]

    assert within_channel_ratios(videos) == {}


def test_a_channel_with_no_views_is_excluded_rather_than_dividing_by_zero() -> None:
    videos = [_video(f"v{i}", "zero", 0) for i in range(5)]

    assert within_channel_ratios(videos) == {}


def _band_videos() -> list[CompetitorVideo]:
    """Five short videos that beat their channel, five long ones that lose."""

    videos: list[CompetitorVideo] = []
    for index in range(5):
        videos.append(
            _video(f"short{index}", "c1", 300, duration_seconds=12.0)
        )
        videos.append(
            _video(f"long{index}", "c1", 50, duration_seconds=45.0)
        )
    return videos


def test_the_winning_duration_band_is_the_one_with_the_best_median_ratio() -> None:
    finding = duration_finding(_band_videos(), our_median_duration=45.0)

    assert finding is not None
    assert "0-15s" in finding.headline
    assert "45" in finding.evidence
    assert finding.samples == 5
    assert finding.thin is False


def test_no_duration_band_is_claimed_without_enough_videos() -> None:
    """Four videos in a bucket is noise; naming it invites acting on noise."""

    videos = [_video(f"v{i}", "c1", 300, duration_seconds=12.0) for i in range(4)]
    videos.extend(_video(f"w{i}", "c1", 50, duration_seconds=45.0) for i in range(4))

    assert duration_finding(videos, our_median_duration=45.0) is None


def test_no_finding_when_we_already_sit_in_the_winning_band() -> None:
    """Advice to keep doing what you do is noise dressed as advice."""

    assert duration_finding(_band_videos(), our_median_duration=12.0) is None


def test_no_duration_advice_when_we_have_no_median_of_our_own() -> None:
    """With no measured posts there is nothing to compare the niche against."""

    assert duration_finding(_band_videos(), our_median_duration=None) is None


def test_a_band_that_barely_beats_the_field_is_not_a_finding() -> None:
    """A 2% edge is the field, not a winner worth recutting an edit for."""

    videos: list[CompetitorVideo] = []
    for index in range(5):
        videos.append(_video(f"short{index}", "c1", 102, duration_seconds=12.0))
        videos.append(_video(f"long{index}", "c1", 98, duration_seconds=45.0))

    assert duration_finding(videos, our_median_duration=45.0) is None


def _pattern(name: str, multiplier: float, samples: int = 6) -> PatternScore:
    return PatternScore(
        kind="title",
        pattern=name,
        samples=samples,
        channels=2,
        median_outperformance=multiplier,
    )


def test_it_names_the_winning_title_features_our_titles_lack() -> None:
    patterns = [_pattern("question", 2.4), _pattern("emoji", 1.8)]

    findings = title_pattern_findings(
        patterns,
        our_titles=["Alcaraz breaks serve 6-5 \U0001f92f"],
    )

    assert len(findings) == 1
    assert "question" in findings[0].headline
    assert "2.40x" in findings[0].evidence
    assert findings[0].samples == 6


def test_a_feature_our_titles_already_use_is_not_advice() -> None:
    findings = title_pattern_findings(
        [_pattern("question", 2.4)],
        our_titles=["Was this the best point ever?"],
    )

    assert findings == ()


def test_hashtag_patterns_are_not_treated_as_title_coverage() -> None:
    """We do not store our own hashtags, so we cannot claim to know them."""

    hashtag = PatternScore(
        kind="hashtag",
        pattern="tennis",
        samples=9,
        channels=3,
        median_outperformance=3.0,
    )

    assert title_pattern_findings([hashtag], our_titles=["a title"]) == ()


def test_a_winning_length_feature_reads_as_a_length_not_a_missing_feature() -> None:
    """You rewrite a title shorter; you do not add 'length_short' to it."""

    findings = title_pattern_findings(
        [_pattern("length_short", 2.1)],
        our_titles=["A medium length title of about seven words"],
    )

    assert len(findings) == 1
    assert "length_short" not in findings[0].headline
    assert "length_short" not in findings[0].action
    assert "4 words or fewer" in findings[0].headline
    assert "Aim for 4 words or fewer" in findings[0].action


def test_no_title_advice_when_we_have_published_no_titles() -> None:
    """With nothing published there is no habit to report, only missing data."""

    assert title_pattern_findings([_pattern("question", 2.4)], our_titles=[]) == ()


def test_a_hashtag_and_a_title_feature_render_differently() -> None:
    """'#goats' and 'an emoji in the title' are different advice.

    Both used to collapse to a bare quoted word ('goats' vs 'emoji'), which
    made a real hashtag indistinguishable from a description of what a title
    contains.
    """

    hashtag_name = display_name("hashtag", "goats")
    title_feature_name = display_name("title", "emoji")

    assert hashtag_name == "#goats"
    assert title_feature_name == "an emoji in the title"
    assert hashtag_name != title_feature_name


def test_a_losing_band_is_not_handed_out_as_a_winner() -> None:
    """0.18x is a clear underperformer; a mutually exclusive band 'winning'
    the ranking does not mean it beat anything.

    Our own titles are short (length_short), so length_medium is not already
    covered - without the outperformance gate this would still produce a
    finding recommending the losing band.
    """

    findings = title_pattern_findings(
        [_pattern("length_medium", 0.18)],
        our_titles=["Short two word title"],
    )

    assert findings == ()


def _snapshot(
    video_id: str,
    retention: float | None,
    *,
    hook: str | None = "a hook",
    account: str = "example_creator_b",
    views: int = 1000,
) -> YouTubePerformanceSnapshot:
    moment = datetime(2026, 8, 10, tzinfo=timezone.utc)
    return YouTubePerformanceSnapshot(
        # video_id requires >= 6 chars; pad the test's short label rather than
        # relaxing the model to fit the test.
        video_id=f"video-{video_id}",
        thread_id=f"thread-{video_id}",
        source_platform=Platform.TIKTOK,
        source_key=f"tiktok:{video_id}",
        origin_account=account,
        hook_text=hook,
        metadata_title=f"title {video_id}",
        duration_seconds=30.0,
        window_hours=24,
        published_at=moment,
        fetched_at=moment,
        views=views,
        average_view_percentage=retention,
    )


def test_a_hook_below_our_median_retention_is_raised_for_review() -> None:
    snapshots = [
        _snapshot("a", 80.0),
        _snapshot("b", 60.0),
        _snapshot("c", 30.0, hook="Bro forgot he was in a real match"),
    ]

    findings = hook_findings(snapshots)

    assert len(findings) == 1
    assert "Bro forgot" in findings[0].evidence
    # Association, never causation: no per-second retention curve exists.
    assert "caused" not in findings[0].headline.lower()


def test_a_hook_finding_carries_the_video_id_it_is_about() -> None:
    """A report attaches a tip to its own video, not by matching evidence text."""

    snapshots = [
        _snapshot("a", 80.0),
        _snapshot("b", 60.0),
        _snapshot("c", 30.0, hook="Bro forgot he was in a real match"),
    ]

    findings = hook_findings(snapshots)

    assert len(findings) == 1
    assert findings[0].subject == "video-c"


def test_hook_findings_are_marked_thin_below_the_confidence_floor() -> None:
    snapshots = [_snapshot("a", 80.0), _snapshot("b", 20.0)]

    findings = hook_findings(snapshots)

    assert findings and all(finding.thin for finding in findings)


def test_source_accounts_are_ranked_by_median_retention() -> None:
    snapshots = [
        _snapshot("a", 80.0, account="good"),
        _snapshot("b", 78.0, account="good"),
        _snapshot("c", 20.0, account="weak"),
        _snapshot("d", 22.0, account="weak"),
    ]

    findings = source_findings(snapshots)

    assert len(findings) == 1
    assert "good" in findings[0].action
    assert "weak" in findings[0].evidence


def test_an_account_with_one_post_is_not_ranked() -> None:
    snapshots = [_snapshot("a", 80.0, account="only"), _snapshot("b", 20.0, account="other")]

    assert source_findings(snapshots) == ()


def test_a_post_only_just_below_the_median_is_not_flagged() -> None:
    """Half of any set sits below its median; that alone is not a finding."""

    snapshots = [
        _snapshot("aa", 62.0),
        _snapshot("bb", 60.0),
        _snapshot("cc", 58.0),
    ]

    assert hook_findings(snapshots) == ()


def test_the_worst_hooks_come_first_so_truncation_keeps_them() -> None:
    # The plan's original values (median 70 against 90/70/20) leave only the
    # 20.0 post clearing the gap threshold, which would make this a
    # single-finding test that cannot exercise sort order. Rebalanced so two
    # findings genuinely survive the gap floor, with the worse one first.
    snapshots = [
        _snapshot("aa", 95.0),
        _snapshot("bb", 94.0),
        _snapshot("cc", 70.0, hook="mildly weak"),
        _snapshot("dd", 20.0, hook="much worse"),
    ]

    findings = hook_findings(snapshots)

    assert len(findings) == 2
    assert "much worse" in findings[0].evidence
    assert "mildly weak" in findings[1].evidence


def test_two_accounts_too_close_together_are_not_ranked() -> None:
    """A one-point gap is not a reason to change where clips come from."""

    snapshots = [
        _snapshot("aa", 61.0, account="one"),
        _snapshot("bb", 61.0, account="one"),
        _snapshot("cc", 60.0, account="two"),
        _snapshot("dd", 60.0, account="two"),
    ]

    assert source_findings(snapshots) == ()


NOW = datetime(2026, 8, 18, tzinfo=timezone.utc)
QUESTION = "Best point ever?"      # title_features -> question, length_short
PLAIN = "A plain rally clip here"  # title_features -> length_medium


def _cohort_videos() -> list[CompetitorVideo]:
    """'question' wins recently and lost before, with both cohorts judgeable.

    Each cohort needs at least MIN_CHANNEL_VIDEOS (5) videos in the channel or
    rank_patterns drops it, and 'question' must sit on at most
    MAX_CHANNEL_PATTERN_COVERAGE (0.8) of each cohort or it is treated as that
    channel's boilerplate. Four of eight satisfies both.
    """

    videos: list[CompetitorVideo] = []
    for index in range(4):
        # Recent: median of the eight is 200, so question runs 1.50x.
        videos.append(_video(f"newq{index}", "c1", 300, title=QUESTION, published_on="20260815"))
        videos.append(_video(f"newp{index}", "c1", 100, title=PLAIN, published_on="20260815"))
        # Older: median of the eight is 125, so question runs 0.40x.
        videos.append(_video(f"oldq{index}", "c1", 50, title=QUESTION, published_on="20260501"))
        videos.append(_video(f"oldp{index}", "c1", 200, title=PLAIN, published_on="20260501"))
    return videos


def test_a_pattern_stronger_in_recent_uploads_is_reported_as_rising() -> None:
    rising, fading = trend_findings(_cohort_videos(), now=NOW)

    assert any("question" in finding.headline for finding in rising)
    # Recency, never velocity: no view history exists to claim growth from.
    assert all("growing" not in finding.evidence for finding in rising)
    assert all("faster" not in finding.evidence for finding in rising)


def test_a_pattern_present_in_only_one_cohort_earns_no_verdict() -> None:
    """One cohort shows a level, not a direction."""

    videos = [
        _video(f"newq{i}", "c1", 300, title=QUESTION, published_on="20260815")
        for i in range(4)
    ]
    videos.extend(
        _video(f"newp{i}", "c1", 100, title=PLAIN, published_on="20260815")
        for i in range(4)
    )
    videos.extend(
        _video(f"oldp{i}", "c1", 150, title=PLAIN, published_on="20260501")
        for i in range(8)
    )

    rising, fading = trend_findings(videos, now=NOW)

    assert not any("question" in finding.headline for finding in rising + fading)


def test_an_unparseable_publish_date_is_skipped_not_fatal() -> None:
    videos = _cohort_videos()
    videos.append(_video("broken", "c1", 100, published_on="not-a-date"))
    videos.append(_video("missing", "c1", 100, published_on=None))

    rising, fading = trend_findings(videos, now=NOW)

    assert isinstance(rising, tuple)


def test_a_trending_length_pattern_reads_as_a_length_not_a_raw_token() -> None:
    """QUESTION is also short, so length_short scores the same 1.50x/0.40x split."""

    rising, fading = trend_findings(_cohort_videos(), now=NOW)

    for finding in rising + fading:
        assert "length_short" not in finding.headline
        assert "length_short" not in finding.action
    assert any("4 words or fewer" in finding.headline for finding in rising)


def _grouped_tag_videos(channel: str, tags: tuple[str, ...]) -> list[CompetitorVideo]:
    """The same 4 recent and 4 older videos carrying every tag in `tags`.

    Because every tag rides the identical set of videos on both sides, their
    recent (ratio, samples) pair is identical too - rank_patterns cannot tell
    them apart, and trend_findings must not pretend otherwise.
    """

    videos: list[CompetitorVideo] = []
    for index in range(4):
        videos.append(_video(f"{channel}newtag{index}", channel, 300, tags=tags, published_on="20260815"))
        videos.append(_video(f"{channel}newplain{index}", channel, 100, published_on="20260815"))
        videos.append(_video(f"{channel}oldtag{index}", channel, 50, tags=tags, published_on="20260501"))
        videos.append(_video(f"{channel}oldplain{index}", channel, 200, published_on="20260501"))
    return videos


def test_co_moving_tags_collapse_into_one_finding() -> None:
    """Same recent ratio, same recent sample count: one observation, not three."""

    videos = _grouped_tag_videos("g1", ("alpha", "bravo", "charlie"))

    rising, fading = trend_findings(videos, now=NOW)

    assert len(rising) == 1
    finding = rising[0]
    assert "alpha" in finding.headline
    assert "bravo" in finding.headline
    assert "charlie" in finding.headline
    assert "cannot tell them apart" in finding.evidence


def _single_tag_trend_videos(channel: str, tag: str, *, recent_tag_views: int) -> list[CompetitorVideo]:
    """One tag on its own channel, scaled by `recent_tag_views`.

    The older side (50 tagged / 200 plain) is held constant across calls, so
    only the recent ratio - and therefore the delta - varies between tags.
    """

    videos: list[CompetitorVideo] = []
    for index in range(4):
        videos.append(_video(f"{channel}new{index}", channel, recent_tag_views, tags=(tag,), published_on="20260815"))
        videos.append(_video(f"{channel}newplain{index}", channel, 100, published_on="20260815"))
        videos.append(_video(f"{channel}old{index}", channel, 50, tags=(tag,), published_on="20260501"))
        videos.append(_video(f"{channel}oldplain{index}", channel, 200, published_on="20260501"))
    return videos


def test_tags_with_different_ratios_stay_separate() -> None:
    videos = (
        _single_tag_trend_videos("h1", "one", recent_tag_views=300)
        + _single_tag_trend_videos("h2", "two", recent_tag_views=600)
    )

    rising, fading = trend_findings(videos, now=NOW)

    assert len(rising) == 2
    headlines = " ".join(finding.headline for finding in rising)
    assert "one" in headlines
    assert "two" in headlines
    assert "together" not in headlines


def test_more_than_max_reported_trends_keeps_the_strongest_movements_first() -> None:
    videos: list[CompetitorVideo] = []
    for index, views in enumerate((300, 350, 400, 450, 500, 550, 600)):
        videos.extend(_single_tag_trend_videos(f"cap{index}", f"tag{index}", recent_tag_views=views))

    rising, fading = trend_findings(videos, now=NOW)

    assert len(rising) == MAX_REPORTED_TRENDS
    # views=600 (tag6) produces the largest recent ratio and so the largest
    # delta against the shared 0.40x older baseline - it must sort first.
    assert "tag6" in rising[0].headline
