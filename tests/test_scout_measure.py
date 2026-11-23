"""Tests for the metadata-only source scout measurer."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

import scout_measure
from config import Settings
from models import Platform, SourceVideoAsset
from services.scraper import TikTokProfileRestrictedError

NOW = datetime(2026, 10, 24, tzinfo=timezone.utc)


def _video(index: int, views: int, title: str, days_ago: float) -> SourceVideoAsset:
    return SourceVideoAsset(
        platform=Platform.TIKTOK,
        origin_account="clipper",
        video_url=f"https://www.tiktok.com/@clipper/video/{7000000000000000000 + index}",
        source_id=str(7000000000000000000 + index),
        published_at=NOW - timedelta(days=days_ago),
        duration_seconds=30,
        view_count=views,
        comment_count=0,
        save_count=0,
        audio_id="a",
        raw_transcript=title,
    )


def test_measure_videos_counts_floors_and_cadence() -> None:
    videos = [
        _video(1, 100_000, "Alcaraz amazing rally point", 2),
        _video(2, 20_000, "Sinner rally", 6),
        _video(3, 2_000, "Alcaraz rally", 10),
        _video(4, 900_000, "my breakfast", 12),
    ]
    result = scout_measure.measure_videos(videos, now=NOW)
    assert result["clips_seen"] == 4
    assert result["tennis_clips"] == 3
    assert result["clips_over_floor"] == {"5000": 2, "15000": 2, "50000": 1}
    assert result["newest_upload_age_days"] == 2.0
    assert result["median_gap_days"] == 4.0
    assert result["views_max"] == 900_000


def test_measure_videos_empty_listing() -> None:
    result = scout_measure.measure_videos([], now=NOW)
    assert result["clips_seen"] == 0
    assert result["newest_upload_age_days"] is None
    assert result["median_gap_days"] is None


@pytest.mark.asyncio
async def test_scout_reports_states_and_never_touches_other_stores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeScraper:
        def __init__(self, **_: object) -> None: ...

        async def __aenter__(self) -> "FakeScraper":
            return self

        async def __aexit__(self, *_: object) -> None: ...

        async def fetch_recent_videos(self, account, platform):
            if account == "blocked":
                raise TikTokProfileRestrictedError()
            if account == "bad handle":
                raise ValueError("TikTok profile must be a plain ASCII account handle")
            return [_video(1, 60_000, "Alcaraz rally point", 1)]

    monkeypatch.setattr(scout_measure, "ScraperService", FakeScraper)
    settings = Settings(
        mock_mode=True, mock_scraper=False,
        tiktok_discovery_provider="yt_dlp",
        tiktok_account_sec_uids={"good": "MS4wLjABAAAA" + "a" * 60},
        _env_file=None,
    )
    results = await scout_measure.scout_accounts(
        ["@Good", "blocked", "bad handle", "good"],
        settings=settings,
        spacing_seconds=0,
    )
    assert [item["account"] for item in results] == ["good", "blocked", "bad handle"]
    assert results[0]["state"] == "measured"
    assert results[0]["secuid_configured"] is True
    assert results[1] == {
        "account": "blocked",
        "secuid_configured": False,
        "state": "unavailable",
        "reason": "profile_restricted",
    }
    assert results[2]["state"] == "invalid_handle"
    assert "| good | measured |" in scout_measure.render_markdown(results)


@pytest.mark.asyncio
async def test_scout_rejects_empty_and_oversized_lists() -> None:
    settings = Settings(
        mock_mode=True, mock_scraper=False, tiktok_discovery_provider="yt_dlp", _env_file=None
    )
    with pytest.raises(ValueError):
        await scout_measure.scout_accounts([], settings=settings)
    with pytest.raises(ValueError):
        await scout_measure.scout_accounts(
            [f"h{i}" for i in range(scout_measure.MAX_ACCOUNTS + 1)],
            settings=settings,
        )
