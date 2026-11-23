"""Minimal YouTube Data API v3 client with quota accounting.

Uses plain HTTPS (httpx, already a pipeline dependency) rather than the Google
client library. The key travels in the ``X-Goog-Api-Key`` header, never in the
URL, so request logging cannot leak it.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import httpx

from metadata_engine import limits
from metadata_engine.store import Store, quota_day, utc_now

API_ROOT = "https://www.googleapis.com/youtube/v3"


class QuotaExhausted(RuntimeError):
    """The next call would exceed this run's configured daily budget."""


class YouTubeApiError(RuntimeError):
    def __init__(self, status: int, reason: str) -> None:
        super().__init__(f"YouTube API returned {status}: {reason}")
        self.status = status
        self.reason = reason

    @property
    def quota_exceeded(self) -> bool:
        return self.reason in {"quotaExceeded", "dailyLimitExceeded", "rateLimitExceeded"}


@dataclass
class QuotaMeter:
    """Charges each call against the Pacific-day budget before it is made."""

    store: Store
    budget: int
    command: str
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    clock: Callable[[], datetime] = utc_now
    used_this_run: int = 0

    def used_today(self) -> int:
        return self.store.quota_used_on(quota_day(self.clock()))

    def remaining(self) -> int:
        return max(0, self.budget - self.used_today())

    def charge(self, method: str) -> None:
        units = limits.QUOTA_COST[method]
        now = self.clock()
        if self.store.quota_used_on(quota_day(now)) + units > self.budget:
            raise QuotaExhausted(
                f"daily budget of {self.budget} units reached before {method}"
            )
        if (
            method == "search.list"
            and self.store.calls_on(quota_day(now), method) >= limits.SEARCH_DAILY_CALL_CAP
        ):
            raise QuotaExhausted("search.list daily call cap reached")
        self.store.record_quota(
            run_id=self.run_id, command=self.command, method=method, units=units, now=now
        )
        self.used_this_run += units


_DURATION = re.compile(
    r"^P(?:(?P<days>\d+)D)?(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?"
    r"(?:(?P<seconds>\d+)S)?)?$"
)


def parse_duration(value: str | None) -> int | None:
    """ISO 8601 duration (``PT1M5S``) to seconds. ``None`` when unparseable."""

    if not value:
        return None
    match = _DURATION.match(value)
    if match is None:
        return None
    parts = {key: int(number or 0) for key, number in match.groupdict().items()}
    return (
        parts["days"] * 86_400 + parts["hours"] * 3_600 + parts["minutes"] * 60 + parts["seconds"]
    )


class YouTubeClient:
    def __init__(
        self,
        api_key: str,
        meter: QuotaMeter,
        *,
        http: httpx.Client | None = None,
    ) -> None:
        self.meter = meter
        self._http = http or httpx.Client(timeout=30.0)
        self._headers = {"X-Goog-Api-Key": api_key, "Accept": "application/json"}

    def close(self) -> None:
        self._http.close()

    def _get(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.meter.charge(method)
        resource = method.split(".", 1)[0]
        response = self._http.get(f"{API_ROOT}/{resource}", params=params, headers=self._headers)
        if response.status_code != 200:
            reason = "unknown"
            try:
                errors = response.json()["error"]["errors"]
                reason = errors[0].get("reason", reason)
            except (ValueError, KeyError, IndexError, TypeError):
                pass
            raise YouTubeApiError(response.status_code, reason)
        return response.json()

    def channel(self, seed: str) -> dict[str, Any] | None:
        """Resolve a channel id (``UC...``) or handle (``@name``) to its resource."""

        params: dict[str, Any] = {"part": "snippet,contentDetails,statistics"}
        if seed.startswith("UC"):
            params["id"] = seed
        else:
            params["forHandle"] = seed if seed.startswith("@") else f"@{seed}"
        items = self._get("channels.list", params).get("items") or []
        return items[0] if items else None

    def uploads(self, playlist_id: str, limit: int) -> Iterator[dict[str, Any]]:
        token: str | None = None
        fetched = 0
        while fetched < limit:
            params: dict[str, Any] = {
                "part": "contentDetails",
                "playlistId": playlist_id,
                "maxResults": min(limits.API_PAGE_SIZE, limit - fetched),
            }
            if token:
                params["pageToken"] = token
            page = self._get("playlistItems.list", params)
            items = page.get("items") or []
            for item in items:
                fetched += 1
                yield item
            token = page.get("nextPageToken")
            if not token or not items:
                return

    def videos(self, video_ids: list[str]) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        for start in range(0, len(video_ids), limits.API_PAGE_SIZE):
            batch = video_ids[start : start + limits.API_PAGE_SIZE]
            page = self._get(
                "videos.list",
                {
                    "part": "snippet,contentDetails,statistics",
                    "id": ",".join(batch),
                    "maxResults": limits.API_PAGE_SIZE,
                },
            )
            found.extend(page.get("items") or [])
        return found

    def search_short_videos(
        self, query: str, *, max_results: int, published_after: datetime
    ) -> list[dict[str, Any]]:
        page = self._get(
            "search.list",
            {
                "part": "snippet",
                "q": query,
                "type": "video",
                "videoDuration": "short",
                "order": "viewCount",
                "publishedAfter": published_after.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "maxResults": min(max_results, limits.API_PAGE_SIZE),
            },
        )
        return page.get("items") or []
