"""Comparable source-account outcomes for the weekly operator report."""

from __future__ import annotations

import statistics
from collections import defaultdict
from dataclasses import dataclass
from typing import Literal, Sequence

from config import Settings
from services.render_telemetry import RenderAccountSummary
from services.youtube_performance import YouTubePerformanceSnapshot


@dataclass(frozen=True, slots=True)
class SourceAccountScore:
    """Mature audience outcomes and recent render reliability for one source."""

    account: str
    mature_posts: int
    subscribers_per_post: float | None
    average_view_percentage: float | None
    render_attempts: int
    render_successes: int
    render_success_rate: float | None
    render_p95_seconds: float | None
    performance_ready: bool
    render_ready: bool
    status: Literal["ready", "provisional"]
    derived_metrics_available: bool
    derived_metrics_label: str | None


def build_source_scorecard(
    snapshots: Sequence[YouTubePerformanceSnapshot],
    render_summaries: Sequence[RenderAccountSummary],
    *,
    settings: Settings,
) -> tuple[SourceAccountScore, ...]:
    """Join only settled, comparable post metrics with bounded render evidence.

    The result is read-only reporting. Source ranking continues to enforce its
    own evidence floors and never bypasses rights or local quality gates.
    """

    performance: dict[str, list[YouTubePerformanceSnapshot]] = defaultdict(list)
    for snapshot in snapshots:
        if (
            snapshot.window_hours != 72
            or snapshot.metrics_source != "analytics_window"
            or not snapshot.origin_account
        ):
            continue
        account = snapshot.origin_account.strip().casefold().lstrip("@")
        if account:
            performance[account].append(snapshot)

    renders = {summary.account: summary for summary in render_summaries}
    accounts = set(performance) | set(renders)
    scores: list[SourceAccountScore] = []
    for account in accounts:
        posts = performance.get(account, [])
        render = renders.get(account)
        retentions = [
            snapshot
            for snapshot in posts
            if snapshot.average_view_percentage is not None
        ]
        derived_allowed = settings.youtube_derived_metrics_compliance_accepted
        retention = _weighted_retention(retentions) if derived_allowed else None
        subscribers_per_post = (
            sum(snapshot.subscribers_gained or 0 for snapshot in posts) / len(posts)
            if posts and derived_allowed
            else None
        )
        render_attempts = render.attempts if render else 0
        performance_ready = (
            len(posts) >= settings.youtube_performance_min_account_posts
        )
        render_ready = (
            render_attempts >= settings.render_telemetry_min_account_attempts
        )
        scores.append(
            SourceAccountScore(
                account=account,
                mature_posts=len(posts),
                subscribers_per_post=subscribers_per_post,
                average_view_percentage=retention,
                render_attempts=render_attempts,
                render_successes=render.successes if render else 0,
                render_success_rate=render.success_rate if render else None,
                render_p95_seconds=render.p95_seconds if render else None,
                performance_ready=performance_ready,
                render_ready=render_ready,
                status="ready"
                if performance_ready and render_ready
                else "provisional",
                derived_metrics_available=derived_allowed,
                derived_metrics_label=(
                    "Independently calculated; not supplied by YouTube."
                    if derived_allowed
                    else None
                ),
            )
        )
    return tuple(
        sorted(
            scores,
            key=lambda item: (
                -item.mature_posts,
                -item.render_attempts,
                item.account,
            ),
        )
    )


def _weighted_retention(
    snapshots: Sequence[YouTubePerformanceSnapshot],
) -> float | None:
    if not snapshots:
        return None
    total_views = sum(snapshot.views for snapshot in snapshots)
    if total_views <= 0:
        return statistics.fmean(
            snapshot.average_view_percentage or 0.0 for snapshot in snapshots
        )
    return sum(
        (snapshot.average_view_percentage or 0.0) * snapshot.views
        for snapshot in snapshots
    ) / total_views


__all__ = ["SourceAccountScore", "build_source_scorecard"]
