"""Bounded public-metadata trend analysis for the platform optimizer."""

from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Sequence

from config import Settings, get_settings
from models import Platform, SourceVideoAsset, TrendMetadataProfile

if TYPE_CHECKING:
    from services.scraper import ScraperService


_HASHTAG_PATTERN = re.compile(r"(?<![A-Za-z0-9_])#[A-Za-z0-9_]{2,50}")
_TOKEN_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9']{1,30}")
_CONTROL_PATTERN = re.compile(r"[\x00-\x1f\x7f]")
_STOP_WORDS = frozenset(
    {
        "about",
        "after",
        "and",
        "are",
        "before",
        "but",
        "for",
        "from",
        "how",
        "into",
        "just",
        "like",
        "match",
        "more",
        "of",
        "on",
        "that",
        "the",
        "this",
        "to",
        "was",
        "with",
    }
)


class TrendIntelligenceService:
    """Create a small, prompt-safe profile from public source metadata.

    The service never downloads media and never sends public posts. Optional
    external search reuses the existing scraper cache and is disabled by
    default so trend research cannot silently add paid provider calls.
    """

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    async def collect(
        self,
        *,
        seed_videos: Sequence[SourceVideoAsset],
        trend_platform: Platform,
        scraper: "ScraperService | None" = None,
    ) -> TrendMetadataProfile:
        """Build a profile from seeds and an optional bounded niche search."""

        videos = list(seed_videos)
        external_search_used = False
        if (
            self.settings.trend_intelligence_external_search_enabled
            and scraper is not None
        ):
            try:
                videos.extend(await scraper.search_youtube_trend_videos())
                external_search_used = True
            except Exception:
                # Trend research is advisory. A provider outage must never stop a
                # quality-approved render or fall back to unbounded retries.
                external_search_used = False

        return self.build_profile(
            videos,
            trend_platform=trend_platform,
            external_search_used=external_search_used,
        )

    def build_profile(
        self,
        videos: Sequence[SourceVideoAsset],
        *,
        trend_platform: Platform,
        external_search_used: bool = False,
    ) -> TrendMetadataProfile:
        """Rank and summarize at most the configured number of public records."""

        unique_videos: dict[str, SourceVideoAsset] = {}
        for video in videos:
            identity = video.source_id or str(video.video_url)
            unique_videos.setdefault(identity, video)

        ranked = sorted(unique_videos.values(), key=self._rank_key, reverse=True)
        bounded = ranked[: self.settings.trend_intelligence_max_samples]
        titles: list[str] = []
        captions: list[str] = []
        hashtag_counts: Counter[str] = Counter()
        phrase_counts: Counter[str] = Counter()

        for video in bounded:
            title, caption = self._title_and_caption(video.raw_transcript)
            self._append_unique(titles, title, self.settings.trend_intelligence_max_examples)
            self._append_unique(
                captions,
                caption,
                self.settings.trend_intelligence_max_examples,
            )
            for hashtag in _HASHTAG_PATTERN.findall(video.raw_transcript):
                hashtag_counts[hashtag.casefold()] += 1
            for phrase in self._phrases(video.raw_transcript):
                phrase_counts[phrase] += 1

        recurring_hashtags = [
            hashtag
            for hashtag, _count in sorted(
                hashtag_counts.items(), key=lambda item: (-item[1], item[0])
            )[:12]
        ]
        recurring_tags = [hashtag.lstrip("#") for hashtag in recurring_hashtags]
        recurring_phrases = [
            phrase
            for phrase, _count in sorted(
                phrase_counts.items(), key=lambda item: (-item[1], item[0])
            )[:12]
        ]
        return TrendMetadataProfile(
            platform=trend_platform,
            sample_size=len(bounded),
            observed_titles=titles,
            observed_captions=captions,
            recurring_hashtags=recurring_hashtags,
            recurring_phrases=recurring_phrases,
            recurring_tags=recurring_tags,
            external_search_used=external_search_used,
            generated_at=datetime.now(timezone.utc),
        )

    @staticmethod
    def _rank_key(video: SourceVideoAsset) -> tuple[float, float, int, str]:
        """Prioritize total reach, normalized interaction, then stable identity."""

        return (
            float(video.engagement_score),
            video.weighted_engagement_rate,
            video.view_count,
            video.source_id or str(video.video_url),
        )

    @staticmethod
    def _sanitize(value: str, limit: int = 240) -> str:
        """Keep public metadata printable and bounded before prompt insertion."""

        cleaned = _CONTROL_PATTERN.sub(" ", value).strip()
        return " ".join(cleaned.split())[:limit].rstrip()

    @classmethod
    def _title_and_caption(cls, raw_text: str) -> tuple[str, str]:
        lines = [cls._sanitize(line) for line in raw_text.splitlines()]
        lines = [line for line in lines if line]
        if not lines:
            return "", ""
        title = lines[0]
        caption = cls._sanitize(" ".join(lines), 240)
        return title, caption

    @classmethod
    def _phrases(cls, raw_text: str) -> set[str]:
        tokens = [token.casefold() for token in _TOKEN_PATTERN.findall(raw_text)]
        phrases: set[str] = set()
        for size in (2, 3):
            for index in range(len(tokens) - size + 1):
                window = tokens[index : index + size]
                if all(token in _STOP_WORDS for token in window):
                    continue
                phrase = " ".join(window)
                if len(phrase) <= 60:
                    phrases.add(phrase)
        return phrases

    @staticmethod
    def _append_unique(values: list[str], value: str, limit: int) -> None:
        if value and value not in values and len(values) < limit:
            values.append(value)
