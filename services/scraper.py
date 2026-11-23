"""Asynchronous scraping provider wrapper."""

from __future__ import annotations

import asyncio
import json
import math
import re
import sys
import time
import unicodedata
from datetime import date, datetime, timezone
from typing import Any
from urllib.parse import quote

import httpx
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from config import Settings, get_settings, secret_value
from models import Platform, SourceVideoAsset
from services.rights_ledger import RightsLedger
from services.scrape_cache import ScrapeResultCache
from services.subprocess_security import (
    communicate_with_cleanup,
    resolve_executable,
    spawn_process,
)
from services.tennis_calendar import TournamentContext, resolve_tournament_context
from services.ytdlp_impersonation import tiktok_impersonation_args


RETRYABLE_HTTP_STATUS_CODES = {408, 409, 425, 429, 500, 502, 503, 504}
YOUTUBE_HANDLE_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
YOUTUBE_VIDEO_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{6,32}$")
YOUTUBE_SEARCH_QUERY_PATTERN = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9 &'.,+\-]{2,119}$"
)
YOUTUBE_DISCOVERY_CACHE_VERSION = "yt-dlp-youtube-v4"
YOUTUBE_DISCOVERY_OUTPUT_TEMPLATE = (
    "%(.{id,title,duration,view_count,like_count,comment_count,timestamp,"
    "upload_date,width,height,uploader_id,uploader,channel,channel_id})j"
)
MAX_YOUTUBE_DISCOVERY_OUTPUT_BYTES = 512 * 1024
MAX_YOUTUBE_PROCESS_ERROR_CHARS = 500
TIKTOK_HANDLE_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
TIKTOK_VIDEO_ID_PATTERN = re.compile(r"^\d{6,32}$")
TIKTOK_DISCOVERY_CACHE_VERSION = "yt-dlp-tiktok-v1"
TIKTOK_DISCOVERY_OUTPUT_TEMPLATE = (
    "%(.{id,title,duration,view_count,like_count,comment_count,repost_count,"
    "timestamp,width,height,uploader})j"
)
MAX_TIKTOK_DISCOVERY_OUTPUT_BYTES = 512 * 1024
YOUTUBE_REPLACEMENT_CACHE_VERSION = "yt-dlp-clean-replacement-v4-official-query"
TENNIS_PLAYER_TERMS = frozenset(
    {
        "alcaraz",
        "djokovic",
        "draper",
        "federer",
        "fonseca",
        "fritz",
        "medvedev",
        "murray",
        "nadal",
        "rune",
        "ruud",
        "shelton",
        "sinner",
        "tsitsipas",
        "zverev",
    }
)
TENNIS_ACTION_TERMS = frozenset(
    {
        "ace",
        "backhand",
        "breakpoint",
        "championship",
        "defence",
        "defense",
        "final",
        "forehand",
        "lob",
        "matchpoint",
        "passing",
        "point",
        "rally",
        "reaction",
        "return",
        "serve",
        "semifinal",
        "slide",
        "sliding",
        "tiebreak",
        "tweener",
        "volley",
        "winner",
    }
)
TENNIS_EVENT_TERMS = frozenset(
    {
        "australianopen",
        "indianwells",
        "madridopen",
        "miamiopen",
        "montecarlo",
        "rolandgarros",
        "romeopen",
        "usopen",
        "wimbledon",
    }
)
TENNIS_EVENT_ALIASES = {
    "australianopen": ("australian open",),
    "canadianopen": (
        "canadian open",
        "national bank open",
        "rogers cup",
        "toronto",
        "montreal",
    ),
    "indianwells": ("indian wells",),
    "madridopen": ("madrid open",),
    "miamiopen": ("miami open",),
    "montecarlo": ("monte carlo",),
    "rolandgarros": ("roland garros", "french open"),
    "romeopen": ("rome open", "italian open"),
    "usopen": ("us open",),
    "wimbledon": ("wimbledon",),
}
REPLACEMENT_MATCH_STOP_WORDS = frozenset(
    {
        "about",
        "after",
        "again",
        "amazing",
        "aura",
        "aurafarming",
        "best",
        "bro",
        "clip",
        "edit",
        "edits",
        "from",
        "great",
        "highlight",
        "highlights",
        "insane",
        "moment",
        "moments",
        "never",
        "short",
        "shorts",
        "tennis",
        "that",
        "this",
        "unbelievable",
        "video",
        "viral",
        "watch",
        "what",
        "when",
        "with",
    }
)


class TikTokProfileDiscoveryError(RuntimeError):
    """Base error for safe, credential-free TikTok profile probes."""

    reason_code = "provider_unavailable"


class TikTokProfileEmptyError(TikTokProfileDiscoveryError):
    """The public profile exists but currently exposes no videos."""

    reason_code = "profile_empty"


class TikTokProfileRestrictedError(TikTokProfileDiscoveryError):
    """The profile cannot be inspected anonymously."""

    reason_code = "profile_restricted"


class TikTokProfileBlockedError(TikTokProfileDiscoveryError):
    """TikTok served no profile data, as it does when it bot-checks the host.

    A datacenter IP gets this intermittently for profiles that list fine from a
    home connection, so it says nothing about the profile itself and is retried.
    """

    reason_code = "provider_blocked"


#: yt-dlp messages that mean TikTok refused or challenged this host rather than
#: describing the profile. The last one is what a secUid listing prints when the
#: post list comes back empty, which a blocked host gets for a public account.
TIKTOK_BLOCK_MARKERS = (
    "unable to extract secondary user id",
    "your ip address is blocked",
    "unable to solve js challenge",
    "unable to extract challenge data",
    "unexpected response from webpage request",
    "requiring login for access",
    "http error 403",
    "http error 429",
    "likely either private or all of their videos are private",
)


#: Failures that describe the provider or the host rather than the profile.
RETRYABLE_TIKTOK_PROFILE_REASON_CODES = frozenset(
    {"provider_unavailable", "provider_blocked"}
)


def _is_retryable_exception(exc: BaseException) -> bool:
    """Return True when an outbound request should be retried."""

    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in RETRYABLE_HTTP_STATUS_CODES
    return isinstance(exc, (httpx.TimeoutException, httpx.TransportError))


def _raise_for_retryable_status(response: httpx.Response) -> None:
    """Raise only for status codes that tenacity should retry."""

    if response.status_code in RETRYABLE_HTTP_STATUS_CODES:
        raise httpx.HTTPStatusError(
            f"retryable HTTP status {response.status_code}",
            request=response.request,
            response=response,
        )


class ScraperService:
    """Fetch and normalize source candidates from configured providers."""

    def __init__(
        self,
        settings: Settings | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._client = client or httpx.AsyncClient(timeout=self.settings.request_timeout_seconds)
        self._owns_client = client is None
        self._cache = ScrapeResultCache(self.settings)

    async def __aenter__(self) -> "ScraperService":
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the owned HTTP client."""

        if self._owns_client:
            await self._client.aclose()

    async def fetch_recent_videos(
        self,
        account: str,
        platform: Platform,
    ) -> list[SourceVideoAsset]:
        """Fetch and normalize recent videos for an AEP account."""

        if self.settings.use_mock_scraper:
            await asyncio.sleep(1)
            return [self._mock_source(account=account, platform=platform)]

        if self.settings.uses_local_youtube_discovery(platform):
            return await self._fetch_local_youtube_with_optional_fallback(account)
        if self.settings.uses_local_tiktok_discovery(platform):
            return await self._fetch_local_tiktok_with_retry(account)

        if self.settings.scraper_provider == "apify":
            actor_id = (
                self.settings.apify_tiktok_actor_id
                if platform == Platform.TIKTOK
                else self.settings.apify_youtube_shorts_actor_id
            )
            cache_args = {
                "account": account,
                "platform": platform,
                "actor_id": actor_id,
            }
            async with self._cache.lock(**cache_args):
                cached = self._cache.load(**cache_args)
                if cached is not None:
                    return cached
                if platform == Platform.TIKTOK:
                    payload = await self._request_apify_tiktok_videos(account=account)
                elif platform == Platform.YOUTUBE_SHORTS:
                    payload = await self._request_apify_youtube_shorts(account=account)
                else:
                    raise ValueError(f"unsupported Apify source platform: {platform.value}")
                videos = self._parse_recent_videos_payload(
                    payload=payload,
                    account=account,
                    platform=platform,
                )
                self._cache.store(**cache_args, videos=videos)
                return videos

        cache_args = {
            "account": account,
            "platform": platform,
            "actor_id": (
                "generic:"
                f"{str(self.settings.scraper_base_url).rstrip('/')}"
                f"/{self.settings.scraper_recent_videos_path.lstrip('/')}"
            ),
        }
        async with self._cache.lock(**cache_args):
            cached = self._cache.load(**cache_args)
            if cached is not None:
                return cached
            response = await self._request_recent_videos(
                account=account,
                platform=platform,
            )
            payload = response.json()
            videos = self._parse_recent_videos_payload(
                payload=payload,
                account=account,
                platform=platform,
            )
            self._cache.store(**cache_args, videos=videos)
            return videos

    async def fetch_recent_profiles(
        self,
        accounts: list[str],
        platform: Platform,
    ) -> list[SourceVideoAsset]:
        """Fetch several profiles in one charge-capped Actor run when supported."""

        normalized_accounts = list(
            dict.fromkeys(account.strip() for account in accounts if account.strip())
        )
        if not normalized_accounts:
            raise ValueError("profile discovery requires at least one account")
        if len(normalized_accounts) > 25:
            raise ValueError("profile discovery accepts at most 25 accounts")
        if self.settings.use_mock_scraper:
            await asyncio.sleep(1)
            return [
                self._mock_source(account=account, platform=platform)
                for account in normalized_accounts
            ]
        if self.settings.uses_local_youtube_discovery(platform):
            return await self._fetch_local_youtube_profiles(normalized_accounts)
        if self.settings.uses_local_tiktok_discovery(platform):
            return await self._fetch_local_tiktok_profiles(normalized_accounts)
        if self.settings.scraper_provider != "apify":
            semaphore = asyncio.Semaphore(self.settings.scraper_max_concurrency)

            async def fetch_one(account: str) -> list[SourceVideoAsset]:
                async with semaphore:
                    return await self.fetch_recent_videos(account, platform)

            results = await asyncio.gather(
                *(fetch_one(account) for account in normalized_accounts),
                return_exceptions=True,
            )
            return [
                video
                for result in results
                if isinstance(result, list)
                for video in result
            ]

        actor_id = (
            self.settings.apify_tiktok_actor_id
            if platform == Platform.TIKTOK
            else self.settings.apify_youtube_shorts_actor_id
        )
        cache_identity = "profiles:" + "|".join(sorted(normalized_accounts))
        cache_args = {
            "account": cache_identity,
            "platform": platform,
            "actor_id": actor_id,
        }
        async with self._cache.lock(**cache_args):
            cached = self._cache.load(**cache_args)
            if cached is not None:
                return cached
            if platform == Platform.TIKTOK:
                actor_input = self._apify_tiktok_profiles_input(normalized_accounts)
            elif platform == Platform.YOUTUBE_SHORTS:
                actor_input = self._apify_youtube_shorts_channels_input(normalized_accounts)
            else:
                raise ValueError(f"unsupported Apify source platform: {platform.value}")
            payload = await self._run_apify_actor(
                actor_id=actor_id,
                actor_input=actor_input,
            )
            videos = self._parse_recent_videos_payload(
                payload=payload,
                account=normalized_accounts[0],
                platform=platform,
            )
            self._cache.store(**cache_args, videos=videos)
            return videos

    async def _fetch_local_youtube_with_optional_fallback(
        self,
        account: str,
    ) -> list[SourceVideoAsset]:
        """Use private local metadata cache, then yt-dlp, then explicit Apify fallback."""

        videos = await self._fetch_local_youtube_cached(account)
        if videos or not self.settings.youtube_apify_fallback_enabled:
            return videos
        return await self._fetch_apify_youtube_profiles_cached([account])

    async def _fetch_local_youtube_profiles(
        self,
        accounts: list[str],
    ) -> list[SourceVideoAsset]:
        """Discover several YouTube profiles locally with bounded concurrency."""

        semaphore = asyncio.Semaphore(
            self.settings.youtube_local_discovery_concurrency
        )

        async def fetch_one(account: str) -> list[SourceVideoAsset]:
            async with semaphore:
                return await self._fetch_local_youtube_cached(account)

        results = await asyncio.gather(
            *(fetch_one(account) for account in accounts),
            return_exceptions=True,
        )
        videos: list[SourceVideoAsset] = []
        missing_accounts: list[str] = []
        failed_accounts: list[str] = []
        for account, result in zip(accounts, results):
            if isinstance(result, list) and result:
                videos.extend(result)
            elif isinstance(result, list):
                missing_accounts.append(account)
            else:
                failed_accounts.append(account)

        if failed_accounts and not videos:
            raise RuntimeError("local YouTube profile discovery failed")

        if missing_accounts and self.settings.youtube_apify_fallback_enabled:
            videos.extend(
                await self._fetch_apify_youtube_profiles_cached(missing_accounts)
            )
        return videos

    async def _fetch_local_youtube_cached(
        self,
        account: str,
    ) -> list[SourceVideoAsset]:
        """Load one YouTube profile from cache or perform free local discovery."""

        normalized_account = self._normalize_youtube_handle(account)
        cache_args = {
            "account": normalized_account,
            "platform": Platform.YOUTUBE_SHORTS,
            "actor_id": (
                f"{YOUTUBE_DISCOVERY_CACHE_VERSION}:"
                f"{self.settings.youtube_local_max_items}"
            ),
        }
        async with self._cache.lock(**cache_args):
            cached = self._cache.load(**cache_args)
            if cached is not None:
                return cached
            payload = await self._request_ytdlp_youtube_videos(normalized_account)
            videos = self._parse_recent_videos_payload(
                payload=payload,
                account=normalized_account,
                platform=Platform.YOUTUBE_SHORTS,
                limit=self.settings.youtube_local_max_items,
            )
            self._cache.store(**cache_args, videos=videos)
            return videos

    async def _fetch_local_tiktok_profiles(
        self,
        accounts: list[str],
    ) -> list[SourceVideoAsset]:
        """Discover rights-cleared TikTok profiles locally without a paid fallback."""

        semaphore = asyncio.Semaphore(
            self.settings.tiktok_local_discovery_concurrency
        )

        async def fetch_one(account: str) -> list[SourceVideoAsset]:
            async with semaphore:
                return await self._fetch_local_tiktok_with_retry(account)

        results = await asyncio.gather(
            *(fetch_one(account) for account in accounts),
            return_exceptions=True,
        )
        videos = [
            video
            for result in results
            if isinstance(result, list)
            for video in result
        ]
        failures = [result for result in results if isinstance(result, BaseException)]
        if not videos and failures:
            raise failures[0]
        return videos

    async def _fetch_local_tiktok_with_retry(
        self,
        account: str,
    ) -> list[SourceVideoAsset]:
        """Retry provider-side TikTok failures; profile states fail at once.

        Scout and the source-health probe both come through here, so a block
        that clears on the second request does not quarantine the profile.
        """

        attempts = self.settings.tiktok_local_profile_attempts
        for attempt in range(1, attempts + 1):
            try:
                return await self._fetch_local_tiktok_cached(account)
            except TikTokProfileDiscoveryError as exc:
                if (
                    exc.reason_code not in RETRYABLE_TIKTOK_PROFILE_REASON_CODES
                    or attempt >= attempts
                ):
                    raise
        raise AssertionError("TikTok profile retry loop exhausted")

    async def _fetch_local_tiktok_cached(
        self,
        account: str,
    ) -> list[SourceVideoAsset]:
        """Load one TikTok profile from cache or perform free local discovery."""

        normalized_account = self._normalize_tiktok_handle(account)
        cache_args = {
            "account": normalized_account,
            "platform": Platform.TIKTOK,
            "actor_id": (
                f"{TIKTOK_DISCOVERY_CACHE_VERSION}:"
                f"{self.settings.tiktok_local_max_items}"
            ),
        }
        async with self._cache.lock(**cache_args):
            cached = self._cache.load(
                **cache_args,
                ttl_seconds=self.settings.tiktok_local_cache_ttl_seconds,
            )
            if cached is not None:
                return cached
            payload = await self._request_ytdlp_tiktok_videos(normalized_account)
            videos = self._parse_recent_videos_payload(
                payload=payload,
                account=normalized_account,
                platform=Platform.TIKTOK,
                limit=self.settings.tiktok_local_max_items,
            )
            self._cache.store(**cache_args, videos=videos)
            return videos

    async def search_youtube_fallback_videos(
        self,
        *,
        as_of: datetime | None = None,
        tournament_context: TournamentContext | None = None,
    ) -> list[SourceVideoAsset]:
        """Run bounded, credential-free YouTube search for review candidates."""

        if not self.settings.youtube_search_fallback_enabled:
            return []
        if self.settings.youtube_discovery_provider != "yt_dlp":
            raise ValueError("local YouTube fallback search requires yt-dlp discovery")
        if self.settings.use_mock_scraper:
            await asyncio.sleep(1)
            return [
                self._mock_source(
                    account="youtube_search",
                    platform=Platform.YOUTUBE_SHORTS,
                )
            ]

        instant = as_of or datetime.now(timezone.utc)
        if instant.tzinfo is None:
            raise ValueError("YouTube fallback timestamp must include a timezone")
        if tournament_context is None:
            tournament_context = self.youtube_search_tournament_context(as_of=instant)
        query_list: list[str] = []
        seen_queries: set[str] = set()
        for query in self.settings.youtube_search_queries:
            effective_query = self._effective_youtube_search_query(
                query,
                on_date=instant.date(),
                tournament_context=tournament_context,
            )
            canonical_query = effective_query.casefold()
            if canonical_query in seen_queries:
                continue
            seen_queries.add(canonical_query)
            query_list.append(effective_query)
        queries = tuple(query_list)
        cache_identity = "search:" + "|".join(queries)
        context_fingerprint = (
            tournament_context.cache_fingerprint
            if tournament_context is not None
            else "no-context"
        )
        cache_args = {
            "account": cache_identity,
            "platform": Platform.YOUTUBE_SHORTS,
            "actor_id": (
                f"{YOUTUBE_DISCOVERY_CACHE_VERSION}:search:"
                f"{self.settings.youtube_search_max_results_per_query}:"
                f"{self.settings.youtube_search_max_total_results}:"
                f"{context_fingerprint}:"
                + ",".join(sorted(self.settings.youtube_search_allowed_accounts))
            ),
        }
        async with self._cache.lock(**cache_args):
            cached = self._cache.load(**cache_args)
            if cached is not None:
                return cached

            semaphore = asyncio.Semaphore(
                self.settings.youtube_local_discovery_concurrency
            )

            async def search_one(query: str) -> dict[str, Any]:
                async with semaphore:
                    return await self._request_ytdlp_youtube_search(query)

            results = await asyncio.gather(
                *(search_one(query) for query in queries),
                return_exceptions=True,
            )
            successful_payloads = [
                payload for payload in results if isinstance(payload, dict)
            ]
            if not successful_payloads:
                raise RuntimeError("every local YouTube fallback query failed")
            videos: list[SourceVideoAsset] = []
            seen_source_ids: set[str] = set()
            for payload in successful_payloads:
                parsed = self._parse_recent_videos_payload(
                    payload=payload,
                    account="youtube_search",
                    platform=Platform.YOUTUBE_SHORTS,
                    limit=self.settings.youtube_search_max_results_per_query,
                )
                for video in parsed:
                    if video.origin_account == "youtube_search":
                        continue
                    source_key = video.source_id or str(video.video_url)
                    normalized_key = source_key.casefold()
                    if normalized_key in seen_source_ids:
                        continue
                    if not self._youtube_search_account_is_allowed(
                        video.origin_account
                    ):
                        continue
                    seen_source_ids.add(normalized_key)
                    videos.append(video)
                    if (
                        len(videos)
                        >= self.settings.youtube_search_max_total_results
                    ):
                        break
                if len(videos) >= self.settings.youtube_search_max_total_results:
                    break

            if videos:
                self._cache.store(**cache_args, videos=videos)
            return videos

    async def search_youtube_trend_videos(self) -> list[SourceVideoAsset]:
        """Search bounded public YouTube metadata for trend research only.

        This path never downloads media and never calls Apify. It has its own
        cache identity so enabling trend research cannot consume the source
        discovery cache or alter source-quality fallback behavior.
        """

        if self.settings.youtube_discovery_provider != "yt_dlp":
            raise ValueError("YouTube trend search requires yt-dlp discovery")
        if self.settings.use_mock_scraper:
            await asyncio.sleep(1)
            return [
                self._mock_source(
                    account="youtube_trend_search",
                    platform=Platform.YOUTUBE_SHORTS,
                )
            ]

        queries = tuple(
            self._normalize_youtube_search_query(query)
            for query in self.settings.trend_intelligence_queries
        )
        cache_identity = "trend-search:" + "|".join(queries)
        cache_args = {
            "account": cache_identity,
            "platform": Platform.YOUTUBE_SHORTS,
            "actor_id": (
                f"{YOUTUBE_DISCOVERY_CACHE_VERSION}:trend:"
                f"{self.settings.youtube_search_max_results_per_query}:"
                f"{self.settings.youtube_search_max_total_results}"
            ),
        }
        async with self._cache.lock(**cache_args):
            cached = self._cache.load(**cache_args)
            if cached is not None:
                return cached

            semaphore = asyncio.Semaphore(
                self.settings.youtube_local_discovery_concurrency
            )

            async def search_one(query: str) -> dict[str, Any]:
                async with semaphore:
                    return await self._request_ytdlp_youtube_search(query)

            results = await asyncio.gather(
                *(search_one(query) for query in queries),
                return_exceptions=True,
            )
            payloads = [
                payload for payload in results if isinstance(payload, dict)
            ]
            if not payloads:
                raise RuntimeError("every local YouTube trend query failed")

            videos: list[SourceVideoAsset] = []
            seen_source_ids: set[str] = set()
            for payload in payloads:
                parsed = self._parse_recent_videos_payload(
                    payload=payload,
                    account="youtube_trend_search",
                    platform=Platform.YOUTUBE_SHORTS,
                    limit=self.settings.youtube_search_max_results_per_query,
                )
                for video in parsed:
                    source_key = (video.source_id or str(video.video_url)).casefold()
                    if source_key in seen_source_ids:
                        continue
                    seen_source_ids.add(source_key)
                    videos.append(video)
                    if len(videos) >= self.settings.youtube_search_max_total_results:
                        break
                if len(videos) >= self.settings.youtube_search_max_total_results:
                    break

            if videos:
                self._cache.store(**cache_args, videos=videos)
            return videos

    async def search_clean_youtube_replacements(
        self,
        source: SourceVideoAsset,
        *,
        as_of: datetime | None = None,
    ) -> list[SourceVideoAsset]:
        """Find a bounded metadata-matched copy on reviewed official channels."""

        if not self.settings.youtube_clean_source_substitution_enabled:
            return []
        if source.platform != Platform.YOUTUBE_SHORTS:
            return []
        if self.settings.youtube_discovery_provider != "yt_dlp":
            raise ValueError("clean-source substitution requires yt-dlp discovery")
        if self.settings.use_mock_scraper:
            return []

        instant = as_of or datetime.now(timezone.utc)
        if instant.tzinfo is None:
            raise ValueError("clean-source search timestamp must include a timezone")
        primary_query = self._clean_youtube_replacement_query(source, as_of=instant)
        queries = [primary_query]
        if self.settings.youtube_same_moment_match_enabled:
            official_query = self._clean_youtube_official_replacement_query(
                source,
                as_of=instant,
            )
            if official_query != primary_query:
                queries.append(official_query)
        source_identity = source.source_id or str(source.video_url)
        cache_args = {
            "account": f"clean-replacement:{source_identity}",
            "platform": Platform.YOUTUBE_SHORTS,
            "actor_id": (
                f"{YOUTUBE_REPLACEMENT_CACHE_VERSION}:"
                f"{self.settings.youtube_search_max_results_per_query}:"
                + ",".join(
                    sorted(self.settings.youtube_clean_replacement_allowed_accounts)
                )
                + ":" + "|".join(queries)
            ),
        }
        async with self._cache.lock(**cache_args):
            cached = self._cache.load(**cache_args)
            if cached is not None:
                return cached

            allowed_accounts = (
                self.settings.youtube_clean_replacement_allowed_accounts
            )
            source_account = source.origin_account.casefold().lstrip("@")
            ranked: list[tuple[float, SourceVideoAsset]] = []
            seen_source_ids: set[str] = set()
            for query in queries:
                payload = await self._request_ytdlp_youtube_search(query)
                parsed = self._parse_recent_videos_payload(
                    payload=payload,
                    account="youtube_clean_replacement",
                    platform=Platform.YOUTUBE_SHORTS,
                    limit=self.settings.youtube_search_max_results_per_query,
                )
                for candidate in parsed:
                    candidate_account = candidate.origin_account.casefold().lstrip("@")
                    candidate_identity = candidate.source_id or str(candidate.video_url)
                    normalized_identity = candidate_identity.casefold()
                    if (
                        candidate.origin_account == "youtube_clean_replacement"
                        or candidate_account == source_account
                        or candidate_account not in allowed_accounts
                        or normalized_identity == source_identity.casefold()
                        or normalized_identity in seen_source_ids
                    ):
                        continue
                    similarity = self._replacement_metadata_similarity(
                        source,
                        candidate,
                    )
                    if similarity <= 0:
                        continue
                    seen_source_ids.add(normalized_identity)
                    ranked.append((similarity, candidate))

            ranked.sort(
                key=lambda item: (item[0], item[1].engagement_score),
                reverse=True,
            )
            videos = [candidate for _score, candidate in ranked]
            if videos:
                self._cache.store(**cache_args, videos=videos)
            return videos

    async def _fetch_apify_youtube_profiles_cached(
        self,
        accounts: list[str],
    ) -> list[SourceVideoAsset]:
        """Run at most one cached, charge-capped Apify fallback for missing profiles."""

        actor_id = self.settings.apify_youtube_shorts_actor_id
        cache_identity = (
            accounts[0]
            if len(accounts) == 1
            else "profiles:" + "|".join(sorted(accounts))
        )
        cache_args = {
            "account": cache_identity,
            "platform": Platform.YOUTUBE_SHORTS,
            "actor_id": actor_id,
        }
        async with self._cache.lock(**cache_args):
            cached = self._cache.load(**cache_args)
            if cached is not None:
                return cached
            payload = await self._run_apify_actor(
                actor_id=actor_id,
                actor_input=self._apify_youtube_shorts_channels_input(accounts),
            )
            videos = self._parse_recent_videos_payload(
                payload=payload,
                account=accounts[0],
                platform=Platform.YOUTUBE_SHORTS,
            )
            self._cache.store(**cache_args, videos=videos)
            return videos

    async def _request_ytdlp_youtube_videos(
        self,
        account: str,
    ) -> dict[str, Any]:
        """Extract bounded YouTube Shorts metadata with a credential-free subprocess."""

        command = self._ytdlp_youtube_discovery_command(account)
        process = await spawn_process(command, runtime="python")
        stdout, stderr = await communicate_with_cleanup(
            process,
            timeout_seconds=self.settings.youtube_local_discovery_timeout_seconds,
            timeout_message="local YouTube discovery timed out",
        )
        if process.returncode != 0:
            raise RuntimeError(
                "local YouTube discovery failed: "
                f"{self._safe_process_error(stderr or stdout)}"
            )
        if len(stdout) > MAX_YOUTUBE_DISCOVERY_OUTPUT_BYTES:
            raise ValueError("local YouTube discovery output exceeded its safety limit")
        return {
            "items": self._parse_ytdlp_youtube_output(
                stdout,
                limit=self.settings.youtube_local_max_items,
            )
        }

    async def _request_ytdlp_tiktok_videos(
        self,
        account: str,
    ) -> dict[str, Any]:
        """Extract bounded TikTok profile metadata with a credential-free subprocess."""

        command = self._ytdlp_tiktok_discovery_command(account)
        process = await spawn_process(command, runtime="python")
        stdout, stderr = await communicate_with_cleanup(
            process,
            timeout_seconds=self.settings.tiktok_local_discovery_timeout_seconds,
            timeout_message="local TikTok discovery timed out",
        )
        if process.returncode != 0:
            raise self._tiktok_profile_discovery_error(stderr or stdout)
        if len(stdout) > MAX_TIKTOK_DISCOVERY_OUTPUT_BYTES:
            raise ValueError("local TikTok discovery output exceeded its safety limit")
        items = self._parse_ytdlp_tiktok_output(
            stdout,
            account=account,
            limit=self.settings.tiktok_local_max_items,
        )
        handle = self._normalize_tiktok_handle(account)
        if (
            not items
            and handle in self.settings.tiktok_account_sec_uids
            and stdout.strip()
        ):
            # The secUid outlives a rename, so its posts now carry another
            # handle and the parser drops every one. Say so rather than report
            # an empty profile.
            raise TikTokProfileDiscoveryError(
                f"TikTok secUid mapped to @{handle} lists another uploader; "
                "refresh TIKTOK_ACCOUNT_SEC_UIDS"
            )
        return {"items": items}

    async def _request_ytdlp_youtube_search(
        self,
        query: str,
    ) -> dict[str, Any]:
        """Extract a bounded metadata-only YouTube search result set."""

        command = self._ytdlp_youtube_search_command(query)
        process = await spawn_process(command, runtime="python")
        stdout, stderr = await communicate_with_cleanup(
            process,
            timeout_seconds=self.settings.youtube_local_discovery_timeout_seconds,
            timeout_message="local YouTube fallback search timed out",
        )
        if process.returncode != 0:
            raise RuntimeError(
                "local YouTube fallback search failed: "
                f"{self._safe_process_error(stderr or stdout)}"
            )
        if len(stdout) > MAX_YOUTUBE_DISCOVERY_OUTPUT_BYTES:
            raise ValueError("local YouTube search output exceeded its safety limit")
        return {
            "items": self._parse_ytdlp_youtube_output(
                stdout,
                limit=self.settings.youtube_search_max_results_per_query,
            )
        }

    def _ytdlp_youtube_discovery_command(self, account: str) -> list[str]:
        """Build a shell-free yt-dlp command that emits only selected metadata."""

        handle = self._normalize_youtube_handle(account)
        channel_url = f"https://www.youtube.com/@{handle}/shorts"
        socket_timeout = min(
            30,
            max(5, int(self.settings.youtube_local_discovery_timeout_seconds / 4)),
        )
        return [
            sys.executable,
            "-m",
            "yt_dlp",
            "--ignore-config",
            "--no-plugin-dirs",
            "--no-js-runtimes",
            "--js-runtimes",
            f"node:{resolve_executable(self.settings.remotion_node_bin)}",
            "--ignore-errors",
            "--skip-download",
            "--no-warnings",
            "--no-progress",
            "--playlist-end",
            str(self.settings.youtube_local_max_items),
            "--socket-timeout",
            str(socket_timeout),
            "--retries",
            "2",
            "--extractor-retries",
            "2",
            "--print",
            YOUTUBE_DISCOVERY_OUTPUT_TEMPLATE,
            "--",
            channel_url,
        ]

    def _ytdlp_tiktok_discovery_command(self, account: str) -> list[str]:
        """Build a shell-free command for bounded TikTok profile metadata."""

        handle = self._normalize_tiktok_handle(account)
        profile_url = f"https://www.tiktok.com/@{handle}"
        # TikTok serves datacenter IPs a profile page without the secUid, so
        # yt-dlp cannot get from the handle to the post list. The list endpoint
        # itself still answers there, given the secUid directly.
        sec_uid = self.settings.tiktok_account_sec_uids.get(handle)
        target = f"tiktokuser:{sec_uid}" if sec_uid else profile_url
        socket_timeout = min(
            30,
            max(5, int(self.settings.tiktok_local_discovery_timeout_seconds / 4)),
        )
        return [
            sys.executable,
            "-m",
            "yt_dlp",
            "--ignore-config",
            "--no-plugin-dirs",
            "--flat-playlist",
            "--ignore-errors",
            "--skip-download",
            "--no-warnings",
            "--no-progress",
            "--playlist-end",
            str(self.settings.tiktok_local_max_items),
            "--socket-timeout",
            str(socket_timeout),
            "--retries",
            "1",
            "--extractor-retries",
            "1",
            "--print",
            TIKTOK_DISCOVERY_OUTPUT_TEMPLATE,
            *tiktok_impersonation_args(self.settings, profile_url),
            "--",
            target,
        ]

    def _ytdlp_youtube_search_command(self, query: str) -> list[str]:
        """Build a shell-free, result-capped yt-dlp search command."""

        normalized_query = self._normalize_youtube_search_query(query)
        result_limit = self.settings.youtube_search_max_results_per_query
        socket_timeout = min(
            30,
            max(5, int(self.settings.youtube_local_discovery_timeout_seconds / 4)),
        )
        return [
            sys.executable,
            "-m",
            "yt_dlp",
            "--ignore-config",
            "--no-plugin-dirs",
            "--no-js-runtimes",
            "--js-runtimes",
            f"node:{resolve_executable(self.settings.remotion_node_bin)}",
            "--ignore-errors",
            "--skip-download",
            "--no-warnings",
            "--no-progress",
            "--playlist-end",
            str(result_limit),
            "--socket-timeout",
            str(socket_timeout),
            "--retries",
            "2",
            "--extractor-retries",
            "2",
            "--print",
            YOUTUBE_DISCOVERY_OUTPUT_TEMPLATE,
            "--",
            f"ytsearch{result_limit}:{normalized_query}",
        ]

    @staticmethod
    def _safe_process_error(output: bytes) -> str:
        """Return a bounded extractor error without persisting source URLs."""

        text = output.decode("utf-8", errors="replace").strip()
        text = re.sub(r"https?://\S+", "[redacted-url]", text)
        return text[-MAX_YOUTUBE_PROCESS_ERROR_CHARS:] or "unknown extractor error"

    @classmethod
    def _tiktok_profile_discovery_error(
        cls,
        output: bytes,
    ) -> TikTokProfileDiscoveryError:
        """Map provider output to a stable code without leaking raw diagnostics."""

        message = cls._safe_process_error(output).casefold()
        if "does not have any videos posted" in message:
            return TikTokProfileEmptyError(
                "TikTok profile has no publicly discoverable videos"
            )
        if "this user's account is private" in message:
            # TikTok's own private-account status (10222) on a profile page that
            # did carry user data. This is the only reliable private signal.
            return TikTokProfileRestrictedError(
                "TikTok profile is not anonymously discoverable"
            )
        if any(marker in message for marker in TIKTOK_BLOCK_MARKERS):
            # The profile page came back without its user data, or the request
            # was challenged. From a home IP the first can mean a wrong handle;
            # from a datacenter IP it is usually a bot check, so it must not be
            # recorded as a private profile.
            return TikTokProfileBlockedError(
                "TikTok returned no profile data for this host"
            )
        if "private or has embedding disabled" in message:
            return TikTokProfileRestrictedError(
                "TikTok profile is not anonymously discoverable"
            )
        return TikTokProfileDiscoveryError("TikTok profile discovery failed")

    @staticmethod
    def _parse_ytdlp_youtube_output(
        output: bytes,
        *,
        limit: int,
    ) -> list[dict[str, Any]]:
        """Normalize compact JSON-lines without retaining extractor URLs or formats."""

        items: list[dict[str, Any]] = []
        for raw_line in output.decode("utf-8", errors="strict").splitlines():
            if not raw_line.strip():
                continue
            try:
                entry = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue
            source_id = str(entry.get("id") or "").strip()
            if not YOUTUBE_VIDEO_ID_PATTERN.fullmatch(source_id):
                continue
            items.append(
                {
                    "id": source_id,
                    "url": f"https://www.youtube.com/shorts/{source_id}",
                    "title": entry.get("title"),
                    "duration": entry.get("duration"),
                    "viewCount": entry.get("view_count"),
                    "likeCount": entry.get("like_count"),
                    "commentCount": entry.get("comment_count"),
                    "timestamp": entry.get("timestamp") or entry.get("upload_date"),
                    "width": entry.get("width"),
                    "height": entry.get("height"),
                    "origin_account": ScraperService._youtube_origin_account(entry),
                }
            )
            if len(items) >= limit:
                break
        return items

    @classmethod
    def _parse_ytdlp_tiktok_output(
        cls,
        output: bytes,
        *,
        account: str,
        limit: int,
    ) -> list[dict[str, Any]]:
        """Normalize selected TikTok metadata without retaining extractor URLs."""

        normalized_account = cls._normalize_tiktok_handle(account)
        items: list[dict[str, Any]] = []
        for raw_line in output.decode("utf-8", errors="strict").splitlines():
            if not raw_line.strip():
                continue
            try:
                entry = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue
            source_id = str(entry.get("id") or "").strip()
            if TIKTOK_VIDEO_ID_PATTERN.fullmatch(source_id) is None:
                continue
            uploader = str(entry.get("uploader") or "").strip().lstrip("@")
            if uploader and uploader.casefold() != normalized_account:
                continue
            items.append(
                {
                    "id": source_id,
                    "url": (
                        f"https://www.tiktok.com/@{normalized_account}/video/{source_id}"
                    ),
                    "title": entry.get("title"),
                    "duration": entry.get("duration"),
                    "viewCount": entry.get("view_count"),
                    "likeCount": entry.get("like_count"),
                    "commentCount": entry.get("comment_count"),
                    "shareCount": entry.get("repost_count"),
                    "timestamp": entry.get("timestamp"),
                    "width": entry.get("width"),
                    "height": entry.get("height"),
                    "origin_account": normalized_account,
                }
            )
            if len(items) >= limit:
                break
        return items

    @staticmethod
    def _normalize_youtube_handle(account: str) -> str:
        """Accept only plain YouTube handles before constructing the channel URL."""

        handle = account.strip().lstrip("@")
        if not YOUTUBE_HANDLE_PATTERN.fullmatch(handle):
            raise ValueError("YouTube profile must be a plain ASCII channel handle")
        return handle.casefold()

    @staticmethod
    def _normalize_tiktok_handle(account: str) -> str:
        """Accept only a plain TikTok handle before constructing the profile URL."""

        handle = account.strip().lstrip("@")
        if TIKTOK_HANDLE_PATTERN.fullmatch(handle) is None:
            raise ValueError("TikTok profile must be a plain ASCII account handle")
        return handle.casefold()

    @staticmethod
    def _normalize_youtube_search_query(query: str) -> str:
        """Reject control characters, URLs, and extractor-like search values."""

        normalized = " ".join(query.strip().split())
        if YOUTUBE_SEARCH_QUERY_PATTERN.fullmatch(normalized) is None:
            raise ValueError(
                "YouTube fallback query must use 3-120 safe ASCII search characters"
            )
        return normalized

    def _clean_youtube_replacement_query(
        self,
        source: SourceVideoAsset,
        *,
        as_of: datetime,
    ) -> str:
        """Build one safe query from the rejected source's public metadata."""

        ordered_tokens = self._replacement_ordered_tokens(source.raw_transcript)
        salient_tokens = []
        for index, token in enumerate(ordered_tokens):
            next_token = (
                ordered_tokens[index + 1]
                if index + 1 < len(ordered_tokens)
                else ""
            )
            is_bounded_shot_count = bool(
                token.isdigit()
                and 2 <= len(token) <= 3
                and next_token in {"shot", "shots", "stroke", "strokes"}
            )
            if (
                token not in REPLACEMENT_MATCH_STOP_WORDS
                and (len(token) >= 3 or is_bounded_shot_count)
            ):
                salient_tokens.append(token)
        query_tokens = list(dict.fromkeys(salient_tokens))[:12]
        if not query_tokens:
            query_tokens = ["tennis", "rally", "point"]
        elif not set(query_tokens).intersection(
            TENNIS_PLAYER_TERMS | TENNIS_ACTION_TERMS
        ):
            query_tokens.extend(("tennis", "point"))
        elif "tennis" not in query_tokens:
            query_tokens.append("tennis")

        query = " ".join(query_tokens)
        if len(query) > 120:
            query = query[:120].rstrip(" &'.,+-")
        return self._normalize_youtube_search_query(query)

    def _clean_youtube_official_replacement_query(
        self,
        source: SourceVideoAsset,
        *,
        as_of: datetime,
    ) -> str:
        """Build one bounded query biased toward reviewed broadcast channels."""

        ordered_tokens = self._replacement_ordered_tokens(source.raw_transcript)
        players = [token for token in ordered_tokens if token in TENNIS_PLAYER_TERMS]
        events = self._replacement_event_terms(source.raw_transcript)
        event_query_tokens = {
            "australianopen": ("australian", "open"),
            "canadianopen": ("toronto",),
            "indianwells": ("indian", "wells"),
            "madridopen": ("madrid", "open"),
            "miamiopen": ("miami", "open"),
            "montecarlo": ("monte", "carlo"),
            "rolandgarros": ("roland", "garros"),
            "romeopen": ("rome", "open"),
            "usopen": ("us", "open"),
            "wimbledon": ("wimbledon",),
        }
        event_tokens = next(
            (
                event_query_tokens[event]
                for event in event_query_tokens
                if event in events
            ),
            (),
        )
        distinctive_tokens: list[str] = []
        for index, token in enumerate(ordered_tokens[:-1]):
            if (
                token.isdigit()
                and 2 <= len(token) <= 3
                and ordered_tokens[index + 1] in {"shot", "shots", "stroke", "strokes"}
            ):
                distinctive_tokens.extend((token, ordered_tokens[index + 1]))
                if "rally" in ordered_tokens:
                    distinctive_tokens.append("rally")
                break
        if players or event_tokens:
            query_tokens = list(
                dict.fromkeys(
                    (
                        *players[:2],
                        *event_tokens,
                        *distinctive_tokens,
                        "tennis",
                        "match",
                        "highlights",
                    )
                )
            )
        else:
            primary_tokens = self._clean_youtube_replacement_query(
                source,
                as_of=as_of,
            ).split()
            query_tokens = list(
                dict.fromkeys(("tennis", "tv", *primary_tokens, "highlights"))
            )
        query = " ".join(query_tokens)
        if len(query) > 120:
            query = query[:120].rstrip(" &'.,+-")
        return self._normalize_youtube_search_query(query)

    @classmethod
    def _replacement_metadata_similarity(
        cls,
        source: SourceVideoAsset,
        candidate: SourceVideoAsset,
    ) -> float:
        """Return a conservative metadata match score, or zero when unrelated."""

        source_tokens = cls._replacement_match_tokens(source.raw_transcript)
        candidate_tokens = cls._replacement_match_tokens(candidate.raw_transcript)
        if not source_tokens or not candidate_tokens:
            return 0.0

        source_players = source_tokens & TENNIS_PLAYER_TERMS
        candidate_players = candidate_tokens & TENNIS_PLAYER_TERMS
        if source_players and not source_players.intersection(candidate_players):
            return 0.0
        source_events = cls._replacement_event_terms(source.raw_transcript)
        candidate_events = cls._replacement_event_terms(candidate.raw_transcript)
        if (
            source_events
            and candidate_events
            and not source_events.intersection(candidate_events)
        ):
            return 0.0
        source_actions = source_tokens & TENNIS_ACTION_TERMS
        candidate_actions = candidate_tokens & TENNIS_ACTION_TERMS
        if (
            source_actions
            and candidate_actions
            and not source_actions.intersection(candidate_actions)
        ):
            return 0.0

        overlap = source_tokens.intersection(candidate_tokens)
        required_overlap = 1 if min(len(source_tokens), len(candidate_tokens)) == 1 else 2
        if len(overlap) < required_overlap:
            return 0.0
        denominator = max(2, min(len(source_tokens), len(candidate_tokens), 8))
        score = len(overlap) / denominator
        return score if score >= 0.25 else 0.0

    @classmethod
    def _replacement_event_terms(cls, value: str) -> set[str]:
        """Return canonical tournament names from safe normalized metadata."""

        normalized = " ".join(cls._replacement_ordered_tokens(value))
        padded = f" {normalized} "
        events = {
            event
            for event, aliases in TENNIS_EVENT_ALIASES.items()
            if any(f" {alias} " in padded for alias in aliases)
        }
        tokens = set(normalized.split())
        events.update(tokens & TENNIS_EVENT_TERMS)
        return events

    @classmethod
    def _replacement_match_tokens(cls, value: str) -> set[str]:
        return {
            token
            for token in cls._replacement_ordered_tokens(value)
            if len(token) >= 3 and token not in REPLACEMENT_MATCH_STOP_WORDS
        }

    @staticmethod
    def _replacement_ordered_tokens(value: str) -> list[str]:
        ascii_value = unicodedata.normalize("NFKD", value).encode(
            "ascii", errors="ignore"
        ).decode("ascii")
        compact = re.sub(r"[^A-Za-z0-9]+", " ", ascii_value).casefold()
        return compact.split()

    def youtube_search_tournament_context(
        self,
        *,
        as_of: date | datetime | None = None,
        on_date: date | None = None,
    ) -> TournamentContext | None:
        """Resolve the local tournament hint used by fallback discovery."""

        if as_of is not None and on_date is not None:
            raise ValueError("provide only one tournament context timestamp")
        return resolve_tournament_context(
            as_of or on_date or datetime.now(timezone.utc),
            enabled=self.settings.youtube_search_tournament_context_enabled,
            override=self.settings.youtube_search_tournament_override,
            override_year=self.settings.youtube_search_tournament_override_year,
            override_expires_at=(
                self.settings.youtube_search_tournament_override_expires_at
            ),
            grace_days=self.settings.youtube_search_tournament_grace_days,
        )

    def _effective_youtube_search_query(
        self,
        query: str,
        *,
        on_date: date | None = None,
        tournament_context: TournamentContext | None = None,
    ) -> str:
        """Bias fixed fallback queries toward the current event and season."""

        base_query = self._normalize_youtube_search_query(query)
        today = on_date or datetime.now(timezone.utc).date()
        suffix_parts: list[str] = []
        if (
            tournament_context is not None
            and tournament_context.name.casefold() not in base_query.casefold()
        ):
            suffix_parts.append(tournament_context.name)
        if (
            self.settings.youtube_search_append_current_year
            and re.search(r"\b(?:19|20)\d{2}\b", base_query) is None
        ):
            suffix_parts.append(
                str(
                    tournament_context.year
                    if tournament_context is not None
                    else today.year
                )
            )
        suffix = " ".join(suffix_parts)
        if suffix:
            max_base_length = 120 - len(suffix) - 1
            if len(base_query) > max_base_length:
                base_query = base_query[:max_base_length].rstrip(" &'.,+-")
            normalized = f"{base_query} {suffix}"
        else:
            normalized = base_query
        return self._normalize_youtube_search_query(normalized)

    @staticmethod
    def _youtube_origin_account(entry: dict[str, Any]) -> str | None:
        """Choose a stable public channel identity without retaining extractor data."""

        for key in ("uploader_id", "channel_id"):
            value = entry.get(key)
            if value is None:
                continue
            account = str(value).strip().lstrip("@")
            if account and len(account) <= 200 and not any(
                ord(character) < 32 for character in account
            ):
                return account
        return None

    def _youtube_search_account_is_allowed(self, account: str) -> bool:
        allowed = self.settings.youtube_search_allowed_accounts
        if not allowed:
            return True
        normalized = account.casefold().lstrip("@")
        return normalized in allowed

    def _require_publishable_search_route(self, platform: Platform) -> None:
        """Refuse the only paid discovery mode when nothing it finds could publish.

        Search returns unknown authors, so an account allowlist cannot be applied
        before the Actor is charged. The ledger check that can be applied first is
        the route: with no active grant from this source platform to any
        destination, every search result is unusable and the spend is wasted.
        """

        if self.settings.use_mock_publisher:
            return
        ledger = RightsLedger(self.settings.rights_ledger_path)
        if any(
            ledger.has_any_active_route_grant(
                source_platform=platform,
                destination_platform=destination,
                destination_territory=self.settings.destination_territory,
            )
            for destination in Platform
            if destination != platform
        ):
            return
        raise ValueError(
            "paid search discovery is blocked: the permission ledger holds no "
            "active grant for any route out of this source platform, so no "
            "search result could be published"
        )

    async def search_recent_videos(
        self,
        queries: list[str],
        platform: Platform,
    ) -> list[SourceVideoAsset]:
        """Search a bounded set of TikTok tennis queries in one Actor run."""

        if platform != Platform.TIKTOK:
            raise ValueError("search discovery is currently supported only for TikTok")
        normalized_queries = list(
            dict.fromkeys(query.strip() for query in queries if query.strip())
        )
        if not normalized_queries:
            raise ValueError("search discovery requires at least one query")
        if len(normalized_queries) > 10 or any(
            len(query) > 100 for query in normalized_queries
        ):
            raise ValueError("search discovery accepts at most ten 100-character queries")
        if self.settings.use_mock_scraper:
            await asyncio.sleep(1)
            return [self._mock_source(account="tennis_search", platform=platform)]
        if self.settings.uses_local_tiktok_discovery(platform):
            raise ValueError(
                "local TikTok discovery supports named profiles only; "
                "paid search fallback is disabled"
            )
        if self.settings.scraper_provider != "apify":
            raise ValueError("search discovery currently requires SCRAPER_PROVIDER=apify")
        self._require_publishable_search_route(platform)

        cache_identity = "search:" + "|".join(sorted(normalized_queries))
        actor_id = self.settings.apify_tiktok_actor_id
        cache_args = {
            "account": cache_identity,
            "platform": platform,
            "actor_id": actor_id,
        }
        async with self._cache.lock(**cache_args):
            cached = self._cache.load(**cache_args)
            if cached is not None:
                return cached
            payload = await self._run_apify_actor(
                actor_id=actor_id,
                actor_input=self._apify_tiktok_search_input(normalized_queries),
            )
            videos = self._parse_recent_videos_payload(
                payload=payload,
                account="tiktok_search",
                platform=platform,
            )
            self._cache.store(**cache_args, videos=videos)
            return videos

    @retry(
        retry=retry_if_exception(_is_retryable_exception),
        wait=wait_exponential(multiplier=1, min=1, max=30),
        stop=stop_after_attempt(3),
        reraise=True,
    )
    async def _request_recent_videos(
        self,
        account: str,
        platform: Platform,
    ) -> httpx.Response:
        """Make the outbound scraping provider request."""

        if secret_value(self.settings.scraper_api_key) is None:
            raise ValueError("SCRAPER_API_KEY is required to fetch recent videos")

        url = self._url(self.settings.scraper_recent_videos_path)
        response = await self._client.get(
            url,
            headers={"Authorization": f"Bearer {self._require_api_key()}"},
            params={
                "account": account,
                "platform": platform.value,
                "limit": self.settings.apify_max_items,
            },
        )
        _raise_for_retryable_status(response)
        response.raise_for_status()
        return response

    async def _request_apify_tiktok_videos(self, account: str) -> dict[str, Any]:
        """Run the configured Apify TikTok Actor and return dataset items."""

        return await self._run_apify_actor(
            actor_id=self.settings.apify_tiktok_actor_id,
            actor_input=self._apify_tiktok_input(account),
        )

    async def _request_apify_youtube_shorts(self, account: str) -> dict[str, Any]:
        """Run the configured Apify YouTube Shorts Actor and return dataset items."""

        return await self._run_apify_actor(
            actor_id=self.settings.apify_youtube_shorts_actor_id,
            actor_input=self._apify_youtube_shorts_input(account),
        )

    async def _run_apify_actor(
        self,
        *,
        actor_id: str,
        actor_input: dict[str, Any],
    ) -> dict[str, Any]:
        """Start one charge-capped Actor run, then poll that exact run and dataset."""

        if secret_value(self.settings.scraper_api_key) is None:
            raise ValueError("SCRAPER_API_KEY is required to run the Apify scraper")
        encoded_actor_id = self._apify_actor_id(actor_id)
        response = await self._start_apify_actor(encoded_actor_id, actor_input)
        response.raise_for_status()
        payload = response.json()
        run = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(run, dict) or not run.get("id"):
            raise ValueError("Apify actor start response did not contain a run id")

        run = await self._wait_for_apify_run(run)
        dataset_id = run.get("defaultDatasetId")
        if not isinstance(dataset_id, str) or not dataset_id:
            raise ValueError("Apify actor run did not return a dataset id")
        status = str(run.get("status") or "").upper()
        items = await self._fetch_apify_dataset(dataset_id)
        if status == "SUCCEEDED":
            return {"items": items}
        if status in {"ABORTED", "TIMED-OUT"} and items:
            return {"items": items}
        raise RuntimeError(f"Apify actor run ended with status {status[:40] or 'unknown'}")

    async def _start_apify_actor(
        self,
        encoded_actor_id: str,
        actor_input: dict[str, Any],
    ) -> httpx.Response:
        """Start once and return immediately so polling owns completion recovery."""

        for attempt in range(3):
            response = await self._client.post(
                self._apify_url(f"/actors/{encoded_actor_id}/runs"),
                params={
                    "timeout": self.settings.apify_run_timeout_seconds,
                    "waitForFinish": 0,
                    "maxItems": self.settings.apify_max_items,
                    "maxTotalChargeUsd": self.settings.apify_max_total_charge_usd,
                    "restartOnError": "false",
                },
                headers={
                    "Authorization": f"Bearer {self._require_api_key()}",
                    "Content-Type": "application/json; charset=UTF-8",
                },
                json=actor_input,
                timeout=httpx.Timeout(
                    connect=self.settings.request_timeout_seconds,
                    read=self.settings.request_timeout_seconds,
                    write=self.settings.request_timeout_seconds,
                    pool=self.settings.request_timeout_seconds,
                ),
            )
            if response.status_code != 429 or attempt == 2:
                return response
            retry_after = response.headers.get("Retry-After", "1")
            try:
                delay = min(30.0, max(1.0, float(retry_after)))
            except ValueError:
                delay = float(2**attempt)
            await asyncio.sleep(delay)
        raise RuntimeError("unreachable Apify start retry state")

    async def _wait_for_apify_run(self, run: dict[str, Any]) -> dict[str, Any]:
        terminal_statuses = {"SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT"}
        deadline = time.monotonic() + self.settings.apify_run_timeout_seconds + 30
        current = run
        run_id = str(current["id"])
        while str(current.get("status") or "").upper() not in terminal_statuses:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return await self._final_apify_run_reconciliation(run_id)
            try:
                current = await self._fetch_apify_run(
                    run_id,
                    wait_seconds=min(30, max(1, int(remaining))),
                )
            except Exception as exc:
                if not _is_retryable_exception(exc):
                    raise
                if time.monotonic() >= deadline:
                    return await self._final_apify_run_reconciliation(run_id)
                await asyncio.sleep(min(2.0, max(0.1, deadline - time.monotonic())))
        return current

    async def _final_apify_run_reconciliation(self, run_id: str) -> dict[str, Any]:
        """Check the known run once more after a sleep or transient poll failure."""

        try:
            current = await self._fetch_apify_run(run_id, wait_seconds=0)
        except Exception as exc:
            if _is_retryable_exception(exc):
                raise TimeoutError(
                    "Apify actor status could not be reconciled after the local deadline"
                ) from None
            raise
        status = str(current.get("status") or "").upper()
        if status not in {"SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT"}:
            raise TimeoutError("Apify actor run did not finish before the local deadline")
        return current

    @retry(
        retry=retry_if_exception(_is_retryable_exception),
        wait=wait_exponential(multiplier=1, min=1, max=10),
        stop=stop_after_attempt(3),
        reraise=True,
    )
    async def _fetch_apify_run(self, run_id: str, *, wait_seconds: int) -> dict[str, Any]:
        response = await self._client.get(
            self._apify_url(f"/actor-runs/{quote(run_id, safe='')}"),
            params={"waitForFinish": wait_seconds},
            headers={"Authorization": f"Bearer {self._require_api_key()}"},
            timeout=wait_seconds + 10,
        )
        _raise_for_retryable_status(response)
        response.raise_for_status()
        payload = response.json()
        current = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(current, dict):
            raise ValueError("Apify run status response was invalid")
        return current

    @retry(
        retry=retry_if_exception(_is_retryable_exception),
        wait=wait_exponential(multiplier=1, min=1, max=10),
        stop=stop_after_attempt(3),
        reraise=True,
    )
    async def _fetch_apify_dataset(self, dataset_id: str) -> list[dict[str, Any]]:
        response = await self._client.get(
            self._apify_url(f"/datasets/{quote(dataset_id, safe='')}/items"),
            params={"clean": "true", "limit": self.settings.apify_max_items},
            headers={"Authorization": f"Bearer {self._require_api_key()}"},
        )
        _raise_for_retryable_status(response)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, list):
            raise ValueError("Apify dataset response must be a JSON list")
        return [item for item in payload if isinstance(item, dict)][
            : self.settings.apify_max_items
        ]

    def _apify_tiktok_input(self, account: str) -> dict[str, Any]:
        """Build a tiny, capped TikTok profile scrape input."""

        return self._apify_tiktok_profiles_input([account])

    def _apify_tiktok_profiles_input(self, accounts: list[str]) -> dict[str, Any]:
        handles = [account.lstrip("@").strip() for account in accounts]
        return {
            "profiles": handles,
            "profileScrapeSections": ["videos"],
            "profileSorting": "latest",
            "excludePinnedPosts": True,
            "resultsPerPage": self.settings.apify_max_items,
            "shouldDownloadVideos": False,
            "shouldDownloadCovers": False,
            "shouldDownloadSlideshowImages": False,
            "downloadSubtitlesOptions": "NEVER_DOWNLOAD_SUBTITLES",
        }

    def _apify_tiktok_search_input(self, queries: list[str]) -> dict[str, Any]:
        """Build one low-cost TikTok video-search request for several tennis queries."""

        return {
            "searchQueries": queries,
            "searchSection": "/video",
            "resultsPerPage": self.settings.apify_max_items,
            "scrapeRelatedSearchWords": False,
            "scrapeAdditionalAuthorMeta": False,
            "shouldDownloadVideos": False,
            "shouldDownloadCovers": False,
            "shouldDownloadSlideshowImages": False,
            "downloadSubtitlesOptions": "NEVER_DOWNLOAD_SUBTITLES",
            "commentsPerPost": 0,
            "maxRepliesPerComment": 0,
        }

    def _apify_youtube_shorts_input(self, account: str) -> dict[str, Any]:
        """Build a tiny, capped YouTube Shorts scrape input."""

        return self._apify_youtube_shorts_channels_input([account])

    def _apify_youtube_shorts_channels_input(
        self,
        accounts: list[str],
    ) -> dict[str, Any]:
        channels = [
            handle if handle.startswith(("http://", "https://")) else handle.lstrip("@")
            for handle in (account.strip() for account in accounts)
        ]
        per_channel_limit = max(
            1,
            math.ceil(self.settings.apify_max_items / len(channels)),
        )
        return {
            "channels": channels,
            "maxResultsShorts": per_channel_limit,
            "oldestPostDate": f"{self.settings.apify_oldest_post_age_days} days",
            "sortChannelShortsBy": "POPULAR",
        }

    @staticmethod
    def _mock_source(account: str, platform: Platform) -> SourceVideoAsset:
        return SourceVideoAsset(
            platform=platform,
            origin_account=account,
            video_url="https://cdn.example.com/mock-source.mp4",
            view_count=100_000,
            comment_count=2_000,
            save_count=3_000,
            audio_id="mock-audio-track",
            raw_transcript=(
                "Alcaraz steps inside the baseline, reads the serve early, "
                "and rips a clean return winner before the opponent can recover."
            ),
        )

    def _require_api_key(self) -> str:
        """Unwrap the provider key at the point of use, failing closed when blank."""

        api_key = secret_value(self.settings.scraper_api_key)
        if api_key is None:
            raise ValueError("SCRAPER_API_KEY is required for live scraping requests")
        return api_key

    def _url(self, path: str) -> str:
        base_url = str(self.settings.scraper_base_url).rstrip("/")
        return f"{base_url}/{path.lstrip('/')}"

    def _apify_url(self, path: str) -> str:
        base_url = str(self.settings.apify_api_base_url).rstrip("/")
        return f"{base_url}/{path.lstrip('/')}"

    @staticmethod
    def _apify_actor_id(actor_id: str) -> str:
        return quote(actor_id.replace("/", "~"), safe="~")

    def _parse_recent_videos_payload(
        self,
        payload: dict[str, Any],
        account: str,
        platform: Platform,
        *,
        limit: int | None = None,
    ) -> list[SourceVideoAsset]:
        """Convert provider JSON into SourceVideoAsset models.

        The exact provider schema can be tightened once SociaVault, ScrapeBadger,
        or Apify documentation is selected. Until then, this parser accepts the
        common key shapes used by scraping APIs and lets Pydantic enforce the
        final contract.
        """

        items = payload.get("videos") or payload.get("items") or payload.get("data") or []
        if isinstance(items, dict):
            items = items.get("videos") or items.get("items") or items.get("records") or []
        if not isinstance(items, list):
            raise ValueError("scraper response must contain a list of videos")

        item_limit = self.settings.apify_max_items if limit is None else limit
        assets: list[SourceVideoAsset] = []
        for item in items[:item_limit]:
            if not isinstance(item, dict) or item.get("error"):
                continue
            try:
                asset = self._parse_video_item(item, account=account, platform=platform)
            except (TypeError, ValueError):
                continue
            if asset is not None:
                assets.append(asset)

        return assets

    def _parse_video_item(
        self,
        item: dict[str, Any],
        *,
        account: str,
        platform: Platform,
    ) -> SourceVideoAsset | None:
        video_url = self._optional_string(
            item,
            "video_url",
            "raw_mp4_url",
            "download_url",
            "media_url",
            "videoUrl",
            "videoMeta.downloadAddr",
            "videoMeta.playAddr",
            "downloadUrl",
            "downloadURL",
            "mediaUrls.0",
            "webVideoUrl",
            "shortUrl",
            "url",
            "shareUrl",
            "link",
        )
        if video_url is None:
            return None
        source_id = self._optional_string(
            item,
            "source_id",
            "videoId",
            "aweme_id",
            "id",
        )
        audio_id = self._optional_string(
            item,
            "audio_id",
            "sound_id",
            "track_id",
            "musicMeta.musicId",
            "musicMeta.musicName",
            "music.title",
            "title",
            "id",
        ) or "unknown-audio"
        headline = self._optional_string(item, "title", "caption")
        description = self._optional_string(
            item,
            "raw_transcript",
            "transcript",
            "captions",
            "text",
            "description",
        )
        transcript_parts = list(
            dict.fromkeys(
                part.strip()
                for part in (headline, description)
                if part is not None and part.strip()
            )
        )
        raw_transcript = "\n".join(transcript_parts)[:10_000] or "No transcript available."
        return SourceVideoAsset(
            platform=platform,
            origin_account=self._string_value(
                self._first_present(
                    item,
                    "origin_account",
                    "account",
                    "authorMeta.name",
                    "author.uniqueId",
                    "author.username",
                    "channelName",
                    "channel.name",
                    "channelTitle",
                    "username",
                )
            )
            or account,
            video_url=video_url,
            source_id=source_id,
            published_at=self._coerce_datetime(
                self._first_present(
                    item,
                    "published_at",
                    "publishedAt",
                    "createTimeISO",
                    "createTime",
                    "timestamp",
                    "uploadDate",
                    "date",
                )
            ),
            duration_seconds=self._coerce_duration_seconds(
                self._first_present(
                    item,
                    "duration_seconds",
                    "durationSeconds",
                    "duration_sec",
                    "durationSec",
                    "lengthSeconds",
                    "length_seconds",
                    "videoMeta.duration",
                    "video.duration",
                    "video_duration",
                    "duration",
                )
            ),
            view_count=self._coerce_int(
                self._first_present(
                    item,
                    "view_count",
                    "views",
                    "playCount",
                    "viewCount",
                    "statistics.viewCount",
                )
                or 0
            ),
            like_count=self._coerce_int(
                self._first_present(
                    item,
                    "like_count",
                    "likes",
                    "likeCount",
                    "diggCount",
                    "diggs",
                    "statistics.likeCount",
                )
                or 0
            ),
            comment_count=self._coerce_int(
                self._first_present(
                    item,
                    "comment_count",
                    "comments",
                    "commentCount",
                    "commentsCount",
                    "statistics.commentCount",
                )
                or 0
            ),
            share_count=self._coerce_int(
                self._first_present(
                    item,
                    "share_count",
                    "shares",
                    "shareCount",
                    "statistics.shareCount",
                )
                or 0
            ),
            save_count=self._coerce_int(
                self._first_present(
                    item,
                    "save_count",
                    "saves",
                    "collectCount",
                    "statistics.favoriteCount",
                )
                or 0
            ),
            audio_id=audio_id,
            raw_transcript=raw_transcript,
            source_width=self._coerce_optional_int(
                self._first_present(item, "width", "videoMeta.width", "video.width")
            ),
            source_height=self._coerce_optional_int(
                self._first_present(item, "height", "videoMeta.height", "video.height")
            ),
        )

    @staticmethod
    def _required_string(item: dict[str, Any], *keys: str) -> str:
        value = ScraperService._optional_string(item, *keys)
        if value is not None:
            return value
        raise ValueError(f"scraper response missing required field; expected one of {keys}")

    @staticmethod
    def _optional_string(item: dict[str, Any], *keys: str) -> str | None:
        for key in keys:
            value = ScraperService._nested_value(item, key)
            value = ScraperService._string_value(value)
            if value is not None and value.strip():
                return value
        return None

    @staticmethod
    def _coerce_int(value: Any) -> int:
        if isinstance(value, str):
            normalized = value.strip().replace(",", "")
            multiplier = 1
            if normalized.lower().endswith("k"):
                normalized = normalized[:-1]
                multiplier = 1_000
            elif normalized.lower().endswith("m"):
                normalized = normalized[:-1]
                multiplier = 1_000_000
            try:
                return int(float(normalized) * multiplier)
            except ValueError as exc:
                raise ValueError(f"expected integer-compatible value, got {value!r}") from exc
        try:
            return int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"expected integer-compatible value, got {value!r}") from exc

    @staticmethod
    def _coerce_optional_int(value: Any) -> int | None:
        if value is None or value == "":
            return None
        parsed = ScraperService._coerce_int(value)
        return parsed if parsed > 0 else None

    @staticmethod
    def _coerce_datetime(value: Any) -> datetime | None:
        if value is None or value == "":
            return None
        if isinstance(value, datetime):
            return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        if isinstance(value, (int, float)):
            timestamp = float(value)
            if timestamp > 10_000_000_000:
                timestamp /= 1000.0
            return datetime.fromtimestamp(timestamp, tz=timezone.utc)

        text = str(value).strip()
        if re.fullmatch(r"\d{8}", text):
            return datetime.strptime(text, "%Y%m%d").replace(tzinfo=timezone.utc)
        if re.fullmatch(r"\d{10,13}(?:\.\d+)?", text):
            timestamp = float(text)
            if timestamp > 10_000_000_000:
                timestamp /= 1000.0
            return datetime.fromtimestamp(timestamp, tz=timezone.utc)
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"expected datetime-compatible value, got {value!r}") from exc
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)

    @staticmethod
    def _coerce_duration_seconds(value: Any) -> float | None:
        if value is None or value == "":
            return None
        if isinstance(value, (int, float)):
            return float(value)

        text = str(value).strip()
        if not text:
            return None
        if ":" in text:
            parts = [float(part) for part in text.split(":")]
            total = 0.0
            for part in parts:
                total = (total * 60.0) + part
            return total
        iso_match = re.fullmatch(
            r"PT(?:(?P<hours>\d+(?:\.\d+)?)H)?"
            r"(?:(?P<minutes>\d+(?:\.\d+)?)M)?"
            r"(?:(?P<seconds>\d+(?:\.\d+)?)S)?",
            text.upper(),
        )
        if iso_match:
            hours = float(iso_match.group("hours") or 0)
            minutes = float(iso_match.group("minutes") or 0)
            seconds = float(iso_match.group("seconds") or 0)
            return (hours * 3600.0) + (minutes * 60.0) + seconds
        try:
            return float(text)
        except ValueError as exc:
            raise ValueError(f"expected duration-compatible value, got {value!r}") from exc

    @staticmethod
    def _first_present(item: dict[str, Any], *keys: str) -> Any:
        for key in keys:
            value = ScraperService._nested_value(item, key)
            if value is not None:
                return value
        return None

    @staticmethod
    def _nested_value(item: dict[str, Any], key: str) -> Any:
        value: Any = item
        for part in key.split("."):
            if isinstance(value, dict):
                value = value.get(part)
                continue
            if isinstance(value, list) and part.isdigit():
                index = int(part)
                if index >= len(value):
                    return None
                value = value[index]
                continue
            return None
        return value

    @staticmethod
    def _string_value(value: Any) -> str | None:
        if value is None:
            return None
        if isinstance(value, list):
            for item in value:
                string_item = ScraperService._string_value(item)
                if string_item:
                    return string_item
            return None
        if isinstance(value, dict):
            return None
        return str(value)
