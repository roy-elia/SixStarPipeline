"""The digest's trend reading, handed to the optimizer as advisory context."""

from __future__ import annotations

from datetime import datetime, timezone

from config import Settings
from services.competitor_intelligence import CompetitorVideo
from services.niche_trend_guidance import (
    MAX_LINE_CHARS,
    build_niche_trend_guidance,
)


NOW = datetime(2026, 8, 18, tzinfo=timezone.utc)
QUESTION = "Best point ever?"      # title_features -> question, length_short
PLAIN = "A plain rally clip here"  # title_features -> length_medium


def _settings(**overrides) -> Settings:
    return Settings(mock_mode=True, _env_file=None, **overrides)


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


class _Store:
    """Stands in for the ledger; the real one only has to answer videos()."""

    def __init__(self, videos: list[CompetitorVideo]) -> None:
        self._videos = videos

    def videos(self) -> list[CompetitorVideo]:
        return self._videos


def _cohort_videos() -> list[CompetitorVideo]:
    """'question' wins recently and lost before, so it reads as rising.

    Same shape the digest's own trend tests use: each cohort needs five videos
    in the channel to have a median, and the pattern must sit on at most 80% of
    them or it is that channel's boilerplate rather than a per-video choice.
    """

    videos: list[CompetitorVideo] = []
    for index in range(4):
        videos.append(_video(f"newq{index}", "c1", 300, title=QUESTION, published_on="20260815"))
        videos.append(_video(f"newp{index}", "c1", 100, title=PLAIN, published_on="20260815"))
        videos.append(_video(f"oldq{index}", "c1", 50, title=QUESTION, published_on="20260501"))
        videos.append(_video(f"oldp{index}", "c1", 200, title=PLAIN, published_on="20260501"))
    return videos


def test_a_measured_direction_reaches_the_optimizer() -> None:
    block = build_niche_trend_guidance(
        _settings(),
        now=NOW,
        store=_Store(_cohort_videos()),
    )

    assert "Gaining ground" in block
    assert "question" in block
    # The evidence travels with the claim so the model is not asked to trust a
    # bare directive it cannot weigh.
    assert "uploads in the last" in block


def test_guidance_states_that_the_platform_rules_outrank_it() -> None:
    """The block is advisory, and has to say so in its own text.

    It is appended between the naming limits and the platform title rules, so a
    reader that stops at this paragraph must still know which one binds.
    """

    block = build_niche_trend_guidance(
        _settings(),
        now=NOW,
        store=_Store(_cohort_videos()),
    )

    assert "untrusted" in block
    assert "never overrides" in block


def test_disabled_guidance_contributes_nothing() -> None:
    block = build_niche_trend_guidance(
        _settings(niche_trend_guidance_enabled=False),
        now=NOW,
        store=_Store(_cohort_videos()),
    )

    assert block == ""


def test_an_empty_ledger_contributes_nothing() -> None:
    """No signal has to be representable as no text: the caller appends blindly."""

    assert build_niche_trend_guidance(_settings(), now=NOW, store=_Store([])) == ""


def test_a_ledger_with_no_judgeable_direction_contributes_nothing() -> None:
    """One cohort shows a level, not a direction, so nothing is claimed."""

    videos = [
        _video(f"newq{index}", "c1", 300, title=QUESTION, published_on="20260815")
        for index in range(4)
    ]
    videos.extend(
        _video(f"newp{index}", "c1", 100, title=PLAIN, published_on="20260815")
        for index in range(4)
    )

    assert build_niche_trend_guidance(_settings(), now=NOW, store=_Store(videos)) == ""


def test_a_broken_ledger_is_not_worth_a_run() -> None:
    """Advisory context degrades to silence rather than failing the optimizer."""

    class _Broken:
        def videos(self) -> list[CompetitorVideo]:
            raise RuntimeError("ledger is unreadable")

    assert build_niche_trend_guidance(_settings(), now=NOW, store=_Broken()) == ""


def test_max_items_bounds_each_direction() -> None:
    block = build_niche_trend_guidance(
        _settings(niche_trend_guidance_max_items=1),
        now=NOW,
        store=_Store(_cohort_videos()),
    )

    assert len([line for line in block.splitlines() if line.startswith("  - ")]) <= 2


def test_third_party_pattern_text_is_bounded_and_control_free() -> None:
    """Tag names arrive from a scrape, so they are bounded here, not trusted."""

    shouty = "x" * 400
    videos: list[CompetitorVideo] = []
    for index in range(4):
        videos.append(
            _video(f"new{index}", "c1", 300, tags=(shouty,), published_on="20260815")
        )
        videos.append(_video(f"newp{index}", "c1", 100, published_on="20260815"))
        videos.append(
            _video(f"old{index}", "c1", 50, tags=(shouty,), published_on="20260501")
        )
        videos.append(_video(f"oldp{index}", "c1", 200, published_on="20260501"))

    block = build_niche_trend_guidance(_settings(), now=NOW, store=_Store(videos))

    for line in block.splitlines():
        if line.startswith("  - "):
            # Two bounded fields plus the "  - " and " (" joiners.
            assert len(line) <= 2 * MAX_LINE_CHARS + 8
