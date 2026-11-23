"""Opt-in discovery: propose new channels into ``candidates``. Never edits seeds."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from metadata_engine.settings import EngineConfig
from metadata_engine.store import Store, utc_now
from metadata_engine.youtube_api import QuotaExhausted, YouTubeApiError, YouTubeClient

log = logging.getLogger(__name__)


@dataclass
class DiscoverSummary:
    queries_run: list[str] = field(default_factory=list)
    queries_skipped: list[str] = field(default_factory=list)
    new_candidates: int = 0
    stopped_reason: str | None = None

    def as_dict(self) -> dict[str, object]:
        return dict(self.__dict__)


def queries_allowed(config: EngineConfig, store: Store, now: datetime) -> list[str]:
    used = store.discovery_queries_since(now - timedelta(days=7))
    room = max(0, config.discovery.max_queries_per_week - used)
    return config.discovery.queries[:room]


def discover(
    config: EngineConfig,
    store: Store,
    client: YouTubeClient,
    *,
    clock: Callable[[], datetime] = utc_now,
) -> DiscoverSummary:
    summary = DiscoverSummary()
    now = clock()
    allowed = queries_allowed(config, store, now)
    summary.queries_skipped = [q for q in config.discovery.queries if q not in allowed]
    seeds = store.known_channel_ids() | set(config.channels)
    published_after = now - timedelta(days=config.discovery.published_within_days)
    for query in allowed:
        try:
            items = client.search_short_videos(
                query,
                max_results=config.discovery.max_results_per_query,
                published_after=published_after,
            )
        except QuotaExhausted as exc:
            summary.stopped_reason = str(exc)
            break
        except YouTubeApiError as exc:
            if not exc.quota_exceeded:
                raise
            summary.stopped_reason = f"YouTube quota exceeded ({exc.reason})"
            break
        store.record_discovery_query(query, clock())
        summary.queries_run.append(query)
        for item in items:
            snippet = item.get("snippet") or {}
            channel_id = snippet.get("channelId")
            if not channel_id or channel_id in seeds:
                continue
            if store.add_candidate(
                channel_id=channel_id,
                title=snippet.get("channelTitle"),
                query=query,
                sample_video_id=(item.get("id") or {}).get("videoId"),
                now=clock(),
            ):
                summary.new_candidates += 1
    if summary.stopped_reason:
        log.warning("discover stopped early: %s", summary.stopped_reason)
    return summary
