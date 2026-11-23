"""A weekly report on what the channel did and what the niche rewarded.

Three sources, deliberately in one place: how much was published, how the
published videos actually held viewers, and which metadata patterns beat their
own channel's median elsewhere. Separately each is a number; together they are
the only way to tell a metadata problem from a supply problem.

The report proposes and never applies. At the sample sizes involved an
auto-tuner would be fitting noise, and the judgement it would be automating is
exactly the judgement worth keeping human. Anything it suggests is phrased as a
change the operator can accept or ignore.

It is also built to say when it does not know. A section with too little behind
it reports that it has too little behind it, rather than presenting a median of
three as a finding.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Sequence

from config import Settings, get_settings
from models import Platform
from services.api_spend import ApiSpendBlocked, read_status as read_api_spend_status
from services.competitor_intelligence import (
    CompetitorIntelligenceStore,
    PatternScore,
    rank_patterns,
)
from services.digest_analysis import (
    DIGEST_PERIOD_DAYS,
    MAX_REPORTED_PATTERNS,
    MIN_OWNED_POSTS_FOR_CONFIDENCE,
    Finding,
    display_name,
)
from services.digest_report import DeepReport, build_deep_report
from services.publish_ledger import PublishLedger
from services.performance_review import PerformanceReviewStore, render_review_lines
from services.render_telemetry import RenderTelemetryStore
from services.source_scorecard import SourceAccountScore, build_source_scorecard
from services.telegram import TELEGRAM_MESSAGE_LIMIT
from services.telegram_review_registry import TelegramReviewRegistry
from services.weekly_report import (
    PipelineRunSummary,
    build_pipeline_run_summary,
    build_weekly_summary,
    weekly_window,
)
from services.youtube_performance import (
    YouTubePerformanceSnapshot,
    YouTubePerformanceStore,
)


#: Failure reasons worth naming. A long tail of one-offs is not a section
#: anybody reads to the end, so the remainder is counted rather than listed.
MAX_REPORTED_FAILURE_REASONS = 5
MAX_PROPOSALS = 3
MAX_ACTIONS = 3
#: A pattern from one channel may describe that channel's tagging habit rather
#: than the niche. It can stay visible in the ranking, but it is not an action.
MIN_PROPOSAL_CHANNELS = 2
_RENDER_FAILURE_STAGES = frozenset(
    {
        "source access",
        "source processing",
        "watermark removal",
        "render",
        "output validation",
    }
)

#: Per-video lines the message carries. The rest are counted and named, because
#: a message that silently drops posts reads the same as one with fewer posts.
MAX_SUMMARY_VIDEOS = 5
MAX_SOURCE_ACCOUNTS = 5


@dataclass(frozen=True, slots=True)
class DigestSection:
    """One titled block of lines, ordered by how much it should survive."""

    title: str
    lines: tuple[str, ...]
    #: Lower drops first when the message will not fit.
    priority: int

    def render(self) -> str:
        return "\n".join((self.title, *(f"  {line}" for line in self.lines)))


@dataclass(frozen=True, slots=True)
class DigestReport:
    """A rendered weekly digest plus the parts it was assembled from."""

    generated_at: datetime
    sections: tuple[DigestSection, ...]
    proposals: tuple[str, ...] = field(default=())

    def as_message(self, limit: int = TELEGRAM_MESSAGE_LIMIT) -> str:
        """Render within the transport's budget, dropping the least useful first.

        Assembled to a budget rather than truncated at the end, because a plain
        cut would take the tail - and the tail is where the proposals are.
        """

        header = f"Weekly digest - {self.generated_at:%Y-%m-%d}"
        kept = sorted(self.sections, key=lambda section: -section.priority)
        while True:
            blocks = [header]
            blocks.extend(
                section.render()
                for section in sorted(kept, key=lambda item: -item.priority)
            )
            if self.proposals:
                blocks.append(
                    "\n".join(
                        ("Worth considering:", *(f"  - {item}" for item in self.proposals))
                    )
                )
            blocks.append("Full report attached.")
            message = "\n\n".join(blocks)
            if len(message) <= limit or len(kept) <= 1:
                return message[:limit]
            kept.pop()


def build_digest(
    settings: Settings | None = None,
    *,
    now: datetime | None = None,
    performance_store: YouTubePerformanceStore | None = None,
    render_telemetry_store: RenderTelemetryStore | None = None,
    competitor_store: CompetitorIntelligenceStore | None = None,
    publish_ledger: PublishLedger | None = None,
    review_registry: TelegramReviewRegistry | None = None,
    deep_report: DeepReport | None = None,
    pipeline_summary: PipelineRunSummary | None = None,
    performance_review_store: PerformanceReviewStore | None = None,
) -> DigestReport:
    """Assemble the weekly digest from the ledgers, without touching a network.

    Pass `deep_report` when the caller already built one - the attached report
    and this summary should describe the same instant, and building it twice
    both opens every ledger twice and risks the two disagreeing if data
    changes, or a day rolls over, between the two calls.
    """

    settings = settings or get_settings()
    instant = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    performance = performance_store or YouTubePerformanceStore(settings=settings)
    render_telemetry = render_telemetry_store or RenderTelemetryStore(settings=settings)
    competitors = competitor_store or CompetitorIntelligenceStore(settings=settings)
    ledger = publish_ledger or PublishLedger(settings=settings)
    registry = review_registry or TelegramReviewRegistry.from_settings(settings)
    run_summary = pipeline_summary or build_pipeline_run_summary(
        settings,
        now=instant,
    )

    snapshots = performance.snapshots(window_hours=24)
    source_scores = build_source_scorecard(
        performance.snapshots(window_hours=72),
        render_telemetry.account_summaries(now=instant),
        settings=settings,
    )
    patterns = (
        rank_patterns(competitors.videos(), limit=MAX_REPORTED_PATTERNS)
        if settings.youtube_derived_metrics_compliance_accepted
        else ()
    )
    deep = deep_report or build_deep_report(
        settings,
        now=instant,
        performance_store=performance,
        competitor_store=competitors,
    )
    sections = [
        _actions_section(deep.actions, run_summary),
        _throughput_section(ledger, instant, settings),
        _reliability_section(registry, ledger, instant, run_summary),
        _owned_section(
            snapshots,
            derived_allowed=settings.youtube_derived_metrics_compliance_accepted,
        ),
        _source_section(source_scores, settings),
        _competitor_section(patterns, competitors.channel_counts()),
        _api_spend_section(settings, instant),
    ]
    if settings.performance_review_enabled:
        sections.append(_performance_review_section(settings, performance_review_store))
    return DigestReport(
        generated_at=instant,
        sections=tuple(sections),
        proposals=_proposals(patterns),
    )


def _performance_review_section(
    settings: Settings,
    store: PerformanceReviewStore | None,
) -> DigestSection:
    """The latest review's findings and the proposals waiting on a decision."""

    try:
        review = (store or PerformanceReviewStore(settings=settings)).latest(
            derived_allowed=settings.youtube_derived_metrics_compliance_accepted
        )
    except Exception as exc:  # noqa: BLE001 - a digest section must not sink the digest
        lines: tuple[str, ...] = (f"review ledger unreadable: {type(exc).__name__}",)
    else:
        lines = (
            render_review_lines(review)
            if review is not None
            else ("no review yet",)
        )
    return DigestSection(title="Performance review", lines=lines, priority=95)


def _api_spend_section(settings: Settings, now: datetime) -> DigestSection:
    """Claude API month-to-date spend against the hard monthly budget."""

    budget = format(settings.anthropic_monthly_budget_usd, "f")
    try:
        status = read_api_spend_status(settings, clock=lambda: now)
    except ApiSpendBlocked as exc:
        lines: tuple[str, ...] = (f"spend ledger unreadable: {str(exc)[:120]}",)
    else:
        if status is None:
            lines = (f"no Claude API calls recorded (budget ${budget})",)
        else:
            spend = status.as_dict()
            lines = (
                f"{spend['month']}: ${spend['spent_usd']} spent, "
                f"${spend['reserved_usd']} reserved, "
                f"${spend['remaining_usd']} of ${spend['monthly_budget_usd']} left",
                f"projected month end ${spend['projected_month_end_usd']}; "
                f"{spend['request_count']} request(s)",
            )
    return DigestSection(title="Claude API spend", lines=lines, priority=40)


def _throughput_section(
    ledger: PublishLedger,
    now: datetime,
    settings: Settings,
) -> DigestSection:
    """Report how much was published, which usually dominates everything else."""

    lines: list[str] = []
    start, end = weekly_window(now)
    cutoff = datetime.combine(start, datetime.min.time(), tzinfo=timezone.utc)
    until = datetime.combine(
        end + timedelta(days=1),
        datetime.min.time(),
        tzinfo=timezone.utc,
    )
    daily_targets = {
        Platform.YOUTUBE_SHORTS: settings.weekly_digest_youtube_daily_target,
        Platform.TIKTOK: settings.weekly_digest_tiktok_daily_target,
    }
    for platform in (Platform.YOUTUBE_SHORTS, Platform.TIKTOK):
        records = ledger.successful_publications(
            destination_platform=platform,
            limit=500,
        )
        recent = 0
        for record in records:
            published = _parse_timestamp(record.get("updated_at"))
            if published is not None and cutoff <= published < until:
                recent += 1
        target = int(daily_targets[platform]) * DIGEST_PERIOD_DAYS
        if target:
            lines.append(
                f"{platform.value}: {recent} of {target} published in "
                f"{DIGEST_PERIOD_DAYS} days"
            )
        else:
            lines.append(f"{platform.value}: no scheduled publishing target")
        # A draft is finished work one tap from being a post, and it is counted
        # nowhere above: publications are what throughput measures. Without
        # this line the digest reports a zero and never says a video is sitting
        # in the app waiting for the only person who can publish it.
        waiting = ledger.drafted_count(
            destination_platform=platform,
            since=cutoff,
            until=until,
        )
        if waiting:
            lines.append(
                f"{waiting} waiting in your {_destination_label(platform)} inbox "
                f"- tap the notification in the app to finish the post"
            )
    return DigestSection(title="Published", lines=tuple(lines), priority=100)


def _destination_label(platform: Platform) -> str:
    """The destination's name as the creator would say it."""

    return "TikTok" if platform is Platform.TIKTOK else "YouTube"


def _reliability_section(
    registry: TelegramReviewRegistry,
    ledger: PublishLedger,
    now: datetime,
    pipeline: PipelineRunSummary,
) -> DigestSection:
    """Report what the pipeline dropped this week, and why it dropped it.

    Sits just under throughput: when work is disappearing, the cause outranks
    per-video retention. Rejections are counted apart from failures because a
    reviewer saying no is a decision, not a fault.
    """

    summary = build_weekly_summary(
        registry=registry,
        ledger=ledger,
        destination_platform=(Platform.YOUTUBE_SHORTS, Platform.TIKTOK),
        now=now,
    )
    lines: list[str] = []
    if pipeline.started:
        lines.append(
            f"before review: {pipeline.stopped_before_review} of "
            f"{pipeline.started} runs stopped; {pipeline.reached_review} reached review"
        )
        lines.extend(
            f"{count}x  {stage}"
            for stage, count in pipeline.failure_stages[
                :MAX_REPORTED_FAILURE_REASONS
            ]
        )
    else:
        lines.append("before review: no scheduled pipeline runs recorded")

    after_review = [f"{summary.failed} failed"]
    if summary.rejected:
        after_review.append(f"{summary.rejected} rejected")
    if summary.drafted:
        after_review.append(f"{summary.drafted} drafted")
    after_review.append(f"{summary.successful} published")
    lines.append("after review: " + ", ".join(after_review))

    if summary.handoff_expired:
        lines.append(
            "operator follow-up: "
            f"{summary.handoff_expired} TikTok Inbox handoff"
            f"{'s' if summary.handoff_expired != 1 else ''} reached the confirmation "
            "deadline"
        )

    # Already ordered worst-first by the summary builder.
    lines.extend(
        f"{count}x  {reason}"
        for reason, count in summary.failure_reasons[:MAX_REPORTED_FAILURE_REASONS]
    )
    remaining = len(summary.failure_reasons) - MAX_REPORTED_FAILURE_REASONS
    if remaining > 0:
        lines.append(f"+{remaining} more")
    return DigestSection(title="What failed", lines=tuple(lines), priority=95)


def _owned_section(
    snapshots: Sequence[YouTubePerformanceSnapshot],
    *,
    derived_allowed: bool = True,
) -> DigestSection:
    """Report each recent video against the channel's own median retention."""

    if not snapshots:
        return DigestSection(
            title="Your posts",
            lines=("no measured posts yet",),
            priority=90,
        )

    retentions = [
        snapshot.average_view_percentage
        for snapshot in snapshots
        if snapshot.average_view_percentage is not None
    ]
    lines: list[str] = []
    if retentions and derived_allowed:
        median = statistics.median(retentions)
        lines.append(f"median day-1 retention: {median:.0f}%")
        lines.append("independently calculated; not supplied by YouTube")
    recent = sorted(snapshots, key=lambda item: item.published_at, reverse=True)[
        :MAX_SUMMARY_VIDEOS
    ]
    for snapshot in recent:
        title = (snapshot.metadata_title or snapshot.video_id)[:44]
        retention = (
            f"{snapshot.average_view_percentage:.0f}%"
            if snapshot.average_view_percentage is not None
            else "no retention"
        )
        lines.append(f"{snapshot.views:>6} views  {retention:>5}  {title}")
    remainder = len(snapshots) - MAX_SUMMARY_VIDEOS
    if remainder > 0:
        lines.append(f"+{remainder} more in the attached report")
    if len(snapshots) < MIN_OWNED_POSTS_FOR_CONFIDENCE:
        # Said plainly rather than implied, because the shape of this section
        # looks identical whether it rests on four posts or forty.
        lines.append(
            f"provisional: {len(snapshots)} measured posts, "
            f"{MIN_OWNED_POSTS_FOR_CONFIDENCE} before these compare meaningfully"
        )
    return DigestSection(title="Your posts", lines=tuple(lines), priority=90)


def _source_section(
    scores: Sequence[SourceAccountScore],
    settings: Settings,
) -> DigestSection:
    """Expose source quality and render cost without promoting thin samples."""

    if not scores:
        return DigestSection(
            title="Source scorecard",
            lines=("no settled post or render outcomes by source yet",),
            priority=85,
        )
    lines: list[str] = []
    if scores[0].derived_metrics_available:
        lines.append("independently calculated; not supplied by YouTube")
    else:
        lines.append("derived audience ratios suppressed pending policy acceptance")
    for score in scores[:MAX_SOURCE_ACCOUNTS]:
        subscribers = (
            f"{score.subscribers_per_post:.2f} subs/post"
            if score.subscribers_per_post is not None
            else "no subscriber result"
        )
        retention = (
            f"{score.average_view_percentage:.0f}% retention"
            if score.average_view_percentage is not None
            else "no retention result"
        )
        renders = (
            f"renders {score.render_successes}/{score.render_attempts} "
            f"({score.render_success_rate:.0%})"
            if score.render_success_rate is not None
            else "no render outcome"
        )
        if score.render_p95_seconds is not None:
            renders += f", p95 {score.render_p95_seconds:.0f}s"
        line = (
            f"{score.account}: {score.mature_posts} mature posts, "
            f"{subscribers}, {retention}; {renders}"
        )
        if score.status == "provisional":
            line += (
                " [provisional: "
                f"{score.mature_posts}/"
                f"{settings.youtube_performance_min_account_posts} posts, "
                f"{score.render_attempts}/"
                f"{settings.render_telemetry_min_account_attempts} renders]"
            )
        lines.append(line)
    remainder = len(scores) - MAX_SOURCE_ACCOUNTS
    if remainder > 0:
        lines.append(f"+{remainder} more source accounts in the ledgers")
    return DigestSection(
        title="Source scorecard",
        lines=tuple(lines),
        priority=85,
    )


def _actions_section(
    actions: Sequence[Finding],
    pipeline: PipelineRunSummary | None = None,
) -> DigestSection:
    """The only section that says what to change, so nothing outranks it."""

    lines: list[str] = []
    if pipeline is not None:
        render_failures = [
            (stage, count)
            for stage, count in pipeline.failure_stages
            if stage in _RENDER_FAILURE_STAGES
        ]
        failed_renders = sum(count for _stage, count in render_failures)
        render_opportunities = failed_renders + pipeline.reached_review
        discovery_failures = dict(pipeline.failure_stages).get("discovery", 0)
    else:
        render_failures = []
        failed_renders = 0
        render_opportunities = 0
        discovery_failures = 0
    if (
        pipeline is not None
        and discovery_failures >= 2
        and pipeline.started
        and discovery_failures / pipeline.started >= 0.20
    ):
        lines.append(
            "Review the active source pool before tuning creative - "
            f"{discovery_failures} of {pipeline.started} scheduled runs stopped "
            "in discovery"
        )
    if (
        failed_renders >= 2
        and render_opportunities
        and failed_renders / render_opportunities >= 0.20
    ):
        stage, count = max(render_failures, key=lambda item: item[1])
        lines.append(
            "Fix rendering losses before tuning metadata - "
            f"{failed_renders} of {render_opportunities} runs that reached rendering "
            f"or review stopped during rendering; {count} stopped at {stage}"
        )
    if (
        pipeline is not None
        and pipeline.metadata_fallback >= 3
        and pipeline.metadata_generated
        and pipeline.metadata_fallback / pipeline.metadata_generated >= 0.50
    ):
        lines.append(
            "Fix metadata grounding before testing titles - "
            f"{pipeline.metadata_fallback} of {pipeline.metadata_generated} "
            "optimization runs used fallback copy"
        )
    lines.extend(
        f"{finding.action} - {finding.evidence}"
        + (" [thin evidence]" if finding.thin else "")
        for finding in actions
    )
    return DigestSection(
        title="Do this week",
        lines=tuple(lines[:MAX_ACTIONS])
        or ("nothing cleared the evidence bar this week",),
        priority=110,
    )


def _competitor_section(
    patterns: Sequence[PatternScore],
    channel_counts: dict[str, int],
) -> DigestSection:
    """Report the patterns that beat their own channel's median elsewhere."""

    if not channel_counts:
        return DigestSection(
            title="In the niche",
            lines=("no competitor channels captured yet",),
            priority=80,
        )
    captured = (
        f"captured {sum(channel_counts.values())} videos from "
        f"{_plural(len(channel_counts), 'channel')}"
    )
    if not patterns:
        return DigestSection(
            title="In the niche",
            lines=(captured, "no pattern has enough samples yet"),
            priority=80,
        )
    # The multiplier is against each pattern's own channel median, so entries
    # below 1.00x are things that underperformed. Naming that stops the whole
    # list reading as a set of recommendations.
    lines = [captured, "multiplier vs each pattern's own channel median:"]
    lines.extend(_pattern_line(pattern) for pattern in patterns)
    return DigestSection(title="In the niche", lines=tuple(lines), priority=80)


def _pattern_line(pattern: PatternScore) -> str:
    """Same layout as PatternScore.as_line(), but with a reader-facing name.

    as_line() is left untouched - competitor_worker.py's operator-facing CLI
    output uses it too, and a raw `kind:pattern` token is the right amount of
    detail there - so this formats the line itself rather than routing
    through it, swapping the token for display_name's translation.
    """

    multiplier = f"{pattern.median_outperformance:.2f}x"
    videos = "video" if pattern.samples == 1 else "videos"
    channels = "channel" if pattern.channels == 1 else "channels"
    return (
        f"{display_name(pattern.kind, pattern.pattern)} -> {multiplier} "
        f"({pattern.samples} {videos}, {pattern.channels} {channels})"
    )


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _proposals(patterns: Sequence[PatternScore]) -> tuple[str, ...]:
    """Turn the strongest tag contrasts into changes an operator can accept.

    Title-length advice used to be derived here too, from the same ranked
    patterns, in its own words. title_pattern_findings now owns that call and
    reports it in "Do this week" - saying it again here would say the same
    thing twice, in two voices. Only tags remain: a tag that outperforms
    elsewhere is a suggestion worth trying, not a claim this channel already
    covers or does not.
    """

    proposals: list[str] = []
    for pattern in patterns:
        if len(proposals) >= MAX_PROPOSALS:
            break
        if pattern.median_outperformance < 1.15:
            continue
        if pattern.kind == "tag" and pattern.channels >= MIN_PROPOSAL_CHANNELS:
            proposals.append(
                f"tag '{pattern.pattern}' runs {pattern.median_outperformance:.2f}x "
                f"elsewhere across {pattern.channels} channel(s); consider it where grounded"
            )
    if not proposals:
        proposals.append(
            "nothing clears the bar this week; more captured channels would help "
            "more than more of our own posts"
        )
    return tuple(proposals[:MAX_PROPOSALS])


def _parse_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


__all__ = [
    "DIGEST_PERIOD_DAYS",
    "DigestReport",
    "DigestSection",
    "build_digest",
]
