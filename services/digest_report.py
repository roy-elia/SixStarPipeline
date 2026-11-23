"""Assemble the deep weekly report from the ledgers, without a network."""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Sequence

from config import Settings, get_settings
from services.competitor_intelligence import (
    ChannelProfile,
    CompetitorIntelligenceStore,
    CompetitorVideo,
    PatternScore,
    build_profile,
    rank_patterns,
)
from services.digest_analysis import (
    DIGEST_PERIOD_DAYS,
    MAX_REPORTED_PATTERNS,
    MAX_SUMMARY_ACTIONS,
    MAX_TIPS_PER_VIDEO,
    Finding,
    duration_finding,
    hook_findings,
    source_findings,
    title_pattern_findings,
    trend_findings,
)
from services.youtube_performance import (
    YouTubePerformanceSnapshot,
    YouTubePerformanceStore,
)


@dataclass(frozen=True, slots=True)
class VideoReview:
    """One of our posts, measured against our own baseline."""

    video_id: str
    title: str
    views: int
    retention: float | None
    retention_delta: float | None
    duration_seconds: float | None
    hook_text: str | None
    origin_account: str | None
    tips: tuple[Finding, ...] = field(default=())


@dataclass(frozen=True, slots=True)
class DeepReport:
    """Everything the weekly report shows, already measured."""

    period_start: date
    period_end: date
    generated_at: datetime
    baseline_posts: int
    actions: tuple[Finding, ...] = field(default=())
    videos: tuple[VideoReview, ...] = field(default=())
    channels: tuple[ChannelProfile, ...] = field(default=())
    patterns: tuple[PatternScore, ...] = field(default=())
    rising: tuple[Finding, ...] = field(default=())
    fading: tuple[Finding, ...] = field(default=())
    method_notes: tuple[str, ...] = field(default=())
    gaps: tuple[str, ...] = field(default=())
    derived_metrics_available: bool = False
    derived_metrics_label: str | None = None


def build_deep_report(
    settings: Settings | None = None,
    *,
    now: datetime | None = None,
    performance_store: YouTubePerformanceStore | None = None,
    competitor_store: CompetitorIntelligenceStore | None = None,
) -> DeepReport:
    settings = settings or get_settings()
    instant = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    performance = performance_store or YouTubePerformanceStore(settings=settings)
    competitors = competitor_store or CompetitorIntelligenceStore(settings=settings)

    snapshots = performance.snapshots(window_hours=24)
    videos = competitors.videos()
    period_start = (instant - timedelta(days=DIGEST_PERIOD_DAYS)).date()
    period_end = instant.date()

    derived_allowed = settings.youtube_derived_metrics_compliance_accepted
    retentions = [
        snapshot.average_view_percentage
        for snapshot in snapshots
        if snapshot.average_view_percentage is not None
    ]
    median_retention = (
        statistics.median(retentions) if retentions and derived_allowed else None
    )
    durations = [
        snapshot.duration_seconds
        for snapshot in snapshots
        if snapshot.duration_seconds is not None
    ]
    median_duration = (
        statistics.median(durations) if durations and derived_allowed else None
    )

    patterns = (
        rank_patterns(videos, limit=MAX_REPORTED_PATTERNS)
        if derived_allowed
        else ()
    )
    our_titles = [
        snapshot.metadata_title for snapshot in snapshots if snapshot.metadata_title
    ]
    title_tips = (
        title_pattern_findings(patterns, our_titles=our_titles)
        if derived_allowed
        else ()
    )
    length_tip = (
        duration_finding(videos, our_median_duration=median_duration)
        if derived_allowed
        else None
    )
    hooks = hook_findings(snapshots) if derived_allowed else ()
    sources = source_findings(snapshots) if derived_allowed else ()
    rising, fading = trend_findings(videos, now=instant) if derived_allowed else ((), ())

    reviewed = [
        snapshot
        for snapshot in snapshots
        if snapshot.published_at.astimezone(timezone.utc).date() >= period_start
    ]
    reviews = tuple(
        VideoReview(
            video_id=snapshot.video_id,
            title=snapshot.metadata_title or snapshot.video_id,
            views=snapshot.views,
            retention=snapshot.average_view_percentage,
            retention_delta=(
                snapshot.average_view_percentage - median_retention
                if snapshot.average_view_percentage is not None
                and median_retention is not None
                else None
            ),
            duration_seconds=snapshot.duration_seconds,
            hook_text=snapshot.hook_text,
            origin_account=snapshot.origin_account,
            tips=_tips_for(snapshot, title_tips, length_tip, hooks),
        )
        for snapshot in reviewed
    )

    actions = _summary_actions(title_tips, length_tip, sources)

    return DeepReport(
        period_start=period_start,
        period_end=period_end,
        generated_at=instant,
        baseline_posts=len(snapshots),
        actions=actions,
        videos=reviews,
        channels=_channels(videos) if derived_allowed else (),
        patterns=tuple(patterns),
        rising=rising,
        fading=fading,
        method_notes=(
            _method_notes()
            if derived_allowed
            else (
                "Derived YouTube metrics and recommendations are suppressed "
                "pending Additional Policy acceptance.",
            )
        ),
        gaps=_gaps(snapshots, videos, actions),
        derived_metrics_available=derived_allowed,
        derived_metrics_label=(
            "Independently calculated; not supplied by YouTube."
            if derived_allowed
            else None
        ),
    )


def _tips_for(
    snapshot: YouTubePerformanceSnapshot,
    title_tips: Sequence[Finding],
    length_tip: Finding | None,
    hooks: Sequence[Finding],
) -> tuple[Finding, ...]:
    """Tips for one post: its own hook first, then advice that applies to all."""

    tips: list[Finding] = [
        finding for finding in hooks if finding.subject == snapshot.video_id
    ]
    if length_tip is not None:
        tips.append(length_tip)
    tips.extend(title_tips)
    return tuple(tips[:MAX_TIPS_PER_VIDEO])


def _summary_actions(
    title_tips: Sequence[Finding],
    length_tip: Finding | None,
    sources: Sequence[Finding],
) -> tuple[Finding, ...]:
    """Give each lever a slot before any lever takes a second one.

    Ordering the levers by concatenation let the most prolific one - titles,
    which can produce six findings - fill every slot and hide the other two
    entirely. A reader cannot tell a lever that had nothing to say from one
    that was crowded out, so each gets its strongest finding first.
    """

    lanes = [list(title_tips), [length_tip] if length_tip is not None else [], list(sources)]
    actions: list[Finding] = []
    for lane in lanes:
        if lane and len(actions) < MAX_SUMMARY_ACTIONS:
            actions.append(lane.pop(0))
    for lane in lanes:
        for finding in lane:
            if len(actions) >= MAX_SUMMARY_ACTIONS:
                return tuple(actions)
            actions.append(finding)
    return tuple(actions)


def _channels(videos: Sequence[CompetitorVideo]) -> tuple[ChannelProfile, ...]:
    # Keyed on channel_id, like rank_patterns and within_channel_ratios do -
    # two channels can legitimately share a display title, and folding them
    # together would blend their subscriber counts and view medians into one
    # profile that describes neither.
    by_channel: dict[str, list[CompetitorVideo]] = {}
    for video in videos:
        by_channel.setdefault(video.channel_id, []).append(video)
    profiles = [
        profile
        for channel_id, channel_videos in by_channel.items()
        if (
            profile := build_profile(
                channel_videos[0].channel_title or channel_id, channel_videos
            )
        )
        is not None
    ]
    profiles.sort(key=lambda profile: -profile.median_views)
    return tuple(profiles)


def _method_notes() -> tuple[str, ...]:
    """State what this report can never support, permanently, not just today.

    These three hold every week regardless of what got measured, so they are
    kept apart from `_gaps` - burying this week's one varying line inside three
    that never change trains the reader to skip the whole section.
    """

    return (
        "Trends compare recent uploads against older ones. The store keeps no "
        "view history, so none of this measures growth over time.",
        "Hashtag patterns are niche recommendations only: we do not store the "
        "hashtags our own posts used, so no coverage claim is possible.",
        "Retention is an average over the whole video. There is no per-second "
        "curve, so no finding here shows where a viewer left.",
    )


def _gaps(
    snapshots: Sequence[YouTubePerformanceSnapshot],
    videos: Sequence[CompetitorVideo],
    actions: Sequence[Finding],
) -> tuple[str, ...]:
    """State what this week's data specifically cannot support.

    Nothing here repeats what "Do this week" already says when `actions` is
    empty - that section states it in the place a reader looks for it, and
    saying it twice would just teach the reader to skip one of the two.
    """

    gaps = []
    if not snapshots:
        gaps.append("No measured posts yet, so there is not enough data to advise.")
    if not videos:
        gaps.append("No competitor captures yet, so there is not enough data to compare against.")
    return tuple(gaps)


__all__ = [
    "DeepReport",
    "VideoReview",
    "build_deep_report",
]
