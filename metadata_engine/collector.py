"""Collect recent uploads and statistics for the seed channels. No LLM."""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from metadata_engine.settings import EngineConfig
from metadata_engine.store import Store, VideoRecord, parse_iso, utc_now
from metadata_engine.youtube_api import (
    QuotaExhausted,
    YouTubeApiError,
    YouTubeClient,
    parse_duration,
)

log = logging.getLogger(__name__)


@dataclass
class CollectSummary:
    channels_seen: int = 0
    channels_unresolved: list[str] = field(default_factory=list)
    videos_new: int = 0
    videos_refreshed: int = 0
    videos_skipped_old: int = 0
    stopped_reason: str | None = None

    def as_dict(self) -> dict[str, object]:
        return dict(self.__dict__)


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def video_record(item: dict[str, Any], *, shorts_max_seconds: int, now: datetime) -> VideoRecord:
    snippet = item.get("snippet") or {}
    stats = item.get("statistics") or {}
    duration = parse_duration((item.get("contentDetails") or {}).get("duration"))
    return VideoRecord(
        video_id=item["id"],
        channel_id=snippet.get("channelId", ""),
        title=snippet.get("title", ""),
        description=snippet.get("description", ""),
        tags=tuple(snippet.get("tags") or ()),
        published_at=parse_iso(snippet["publishedAt"]),
        duration_seconds=duration,
        # Heuristic: the API has no Shorts flag. A zero duration is a live or
        # upcoming stream, not a Short.
        is_short=duration is not None and 0 < duration <= shorts_max_seconds,
        view_count=_int(stats.get("viewCount")),
        like_count=_int(stats.get("likeCount")),
        comment_count=_int(stats.get("commentCount")),
        fetched_at=now,
    )


def targets(config: EngineConfig) -> list[tuple[str, str]]:
    """(seed, role) pairs: competitors first, then your own channel."""

    pairs = [(seed, "seed") for seed in config.channels]
    if config.own_channel:
        pairs.append((config.own_channel, "own"))
    return pairs


def plan(config: EngineConfig, store: Store) -> dict[str, object]:
    """What a collect run would do, without any network call."""

    pages = math.ceil(config.collector.uploads_per_channel / 50)
    pairs = targets(config)
    unresolved = [seed for seed, _ in pairs if store.channel_for_seed(seed) is None]
    per_channel_max = pages + pages  # playlistItems pages + videos.list batches
    estimate = len(unresolved) + len(pairs) * per_channel_max
    return {
        "channels": len(config.channels),
        "own_channel": config.own_channel or None,
        "channels_to_resolve": unresolved,
        "uploads_per_channel": config.collector.uploads_per_channel,
        "refresh_window_days": config.collector.refresh_window_days,
        "shorts_max_seconds": config.collector.shorts_max_seconds,
        "estimated_max_units": estimate,
        "daily_budget": config.collector.daily_quota_budget,
    }


def collect(
    config: EngineConfig,
    store: Store,
    client: YouTubeClient,
    *,
    clock: Callable[[], datetime] = utc_now,
) -> CollectSummary:
    summary = CollectSummary()
    refresh_cutoff = clock() - timedelta(days=config.collector.refresh_window_days)
    try:
        for seed, role in targets(config):
            row = store.channel_for_seed(seed)
            if row is not None and row["role"] != role:
                store.set_channel_role(row["channel_id"], role)
            if row is None or not row["uploads_playlist_id"]:
                resource = client.channel(seed)
                if resource is None:
                    log.warning("channel %s did not resolve", seed)
                    summary.channels_unresolved.append(seed)
                    continue
                uploads = (
                    (resource.get("contentDetails") or {})
                    .get("relatedPlaylists", {})
                    .get("uploads")
                )
                store.upsert_channel(
                    channel_id=resource["id"],
                    seed=seed,
                    title=(resource.get("snippet") or {}).get("title"),
                    uploads_playlist_id=uploads,
                    subscriber_count=_int(
                        (resource.get("statistics") or {}).get("subscriberCount")
                    ),
                    now=clock(),
                    role=role,
                )
                row = store.channel_for_seed(seed)
            if row is None or not row["uploads_playlist_id"]:
                summary.channels_unresolved.append(seed)
                continue
            summary.channels_seen += 1
            listed = [
                item["contentDetails"]["videoId"]
                for item in client.uploads(
                    row["uploads_playlist_id"], config.collector.uploads_per_channel
                )
                if (item.get("contentDetails") or {}).get("videoId")
            ]
            known = store.video_published_at(listed)
            to_fetch: list[str] = []
            for video_id in listed:
                published = known.get(video_id)
                if published is None or published >= refresh_cutoff:
                    to_fetch.append(video_id)
                else:
                    summary.videos_skipped_old += 1
            # Young videos that slid out of the recent-uploads window still need
            # their growth tracked.
            for video_id in store.young_video_ids(row["channel_id"], since=refresh_cutoff):
                if video_id not in to_fetch:
                    to_fetch.append(video_id)
            for item in client.videos(to_fetch):
                record = video_record(
                    item, shorts_max_seconds=config.collector.shorts_max_seconds, now=clock()
                )
                if item["id"] in known:
                    summary.videos_refreshed += 1
                else:
                    summary.videos_new += 1
                store.upsert_video(record)
    except QuotaExhausted as exc:
        summary.stopped_reason = str(exc)
        log.warning("collect stopped early: %s", exc)
    except YouTubeApiError as exc:
        if not exc.quota_exceeded:
            raise
        summary.stopped_reason = f"YouTube quota exceeded ({exc.reason})"
        log.warning("collect stopped early: %s", summary.stopped_reason)
    return summary
