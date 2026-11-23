"""Tests for rights-isolated source prospect discovery."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from config import Settings
from models import Platform, SourceVideoAsset
import manage_sources
import services.source_prospect_discovery as prospect_discovery
from services.rights_ledger import RightsGrant, RightsLedger
from services.source_registry import SourceRegistry


def _asset(account: str, source_id: str, transcript: str) -> SourceVideoAsset:
    return SourceVideoAsset(
        platform=Platform.TIKTOK,
        origin_account=account,
        video_url=f"https://www.tiktok.com/@{account}/video/{source_id}",
        source_id=source_id,
        duration_seconds=36,
        view_count=250_000,
        like_count=8_000,
        comment_count=100,
        save_count=0,
        audio_id=source_id,
        raw_transcript=transcript,
    )


@pytest.mark.asyncio
async def test_discovery_keeps_unapproved_prospects_out_of_active_pool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    settings = Settings(
        mock_mode=True,
        mock_scraper=False,
        tiktok_discovery_provider="yt_dlp",
        approved_source_accounts={"licensed"},
        source_registry_path=runs_dir / "source_registry.sqlite",
        scraper_cache_dir=runs_dir / "cache",
        _env_file=None,
    )

    class FakeScraper:
        def __init__(self, **kwargs: object) -> None:
            pass

        async def __aenter__(self) -> "FakeScraper":
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def fetch_recent_videos(
            self,
            account: str,
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            return [_asset(account, f"{account}-1", "Alcaraz wins a long rally")]

    class FakeRights:
        def active_grant_for(self, **kwargs: object) -> object | None:
            return object()

    monkeypatch.setattr(prospect_discovery, "ScraperService", FakeScraper)
    registry = SourceRegistry(settings, runs_dir=runs_dir)

    result = await prospect_discovery.discover_source_prospects(
        settings=settings,
        registry=registry,
        rights=FakeRights(),  # type: ignore[arg-type]
        accounts=("unapproved", "licensed"),
        source=Platform.TIKTOK,
        destination=Platform.YOUTUBE_SHORTS,
    )

    assert result["relevant"] == ["licensed", "unapproved"]
    assert result["promoted"] == ["licensed"]
    assert result["new_relevant_without_rights"] == ["unapproved"]
    assert result["rights_gate_bypassed"] is False
    assert registry.get(
        "unapproved",
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
    ) is None
    assert registry.get(
        "licensed",
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
    ) is not None
    assert {
        prospect.account for prospect in registry.list_prospects()
    } == {"licensed", "unapproved"}

    repeated = await prospect_discovery.discover_source_prospects(
        settings=settings,
        registry=registry,
        rights=FakeRights(),  # type: ignore[arg-type]
        accounts=("unapproved", "licensed"),
        source=Platform.TIKTOK,
        destination=Platform.YOUTUBE_SHORTS,
        minimum_interval_seconds=24 * 60 * 60,
    )
    assert repeated["probed"] == 0
    assert repeated["promoted"] == []
    assert repeated["new_relevant_without_rights"] == []


def test_prospect_metrics_never_make_profile_active(tmp_path: Path) -> None:
    settings = Settings(mock_mode=True, _env_file=None)
    registry = SourceRegistry(settings, runs_dir=tmp_path)

    registry.record_prospect(
        "public_profile",
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        prospect_state="relevant",
        candidate_count=5,
        tennis_candidate_count=4,
        max_view_count=1_000_000,
        reason_code=None,
        discovery_basis="official_tennis_ecosystem",
    )

    assert registry.list_prospects()[0].account == "public_profile"
    assert registry.active_accounts(
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
    ) == []


def test_prospect_registry_rejects_raw_provider_errors(tmp_path: Path) -> None:
    settings = Settings(mock_mode=True, _env_file=None)
    registry = SourceRegistry(settings, runs_dir=tmp_path)

    with pytest.raises(ValueError, match="reason code"):
        registry.record_prospect(
            "public_profile",
            source_platform=Platform.TIKTOK,
            destination_platform=Platform.YOUTUBE_SHORTS,
            prospect_state="unavailable",
            candidate_count=0,
            tennis_candidate_count=0,
            max_view_count=0,
            reason_code="HTTP 403 from private provider URL",
            discovery_basis="official_tennis_ecosystem",
        )


def test_enabling_a_registered_source_rechecks_current_rights(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs_dir = tmp_path / "runs"
    settings = Settings(
        mock_mode=True,
        approved_source_accounts={"licensed"},
        rights_ledger_path=runs_dir / "rights.sqlite",
        source_registry_path=runs_dir / "source_registry.sqlite",
        _env_file=None,
    )
    monkeypatch.setattr(manage_sources, "get_settings", lambda: settings)
    registry = SourceRegistry(settings, runs_dir=runs_dir)
    registry.register_many(
        ["licensed"],
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
    )
    registry.set_enabled(
        "licensed",
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        enabled=False,
    )

    with pytest.raises(ValueError, match="active rights grant"):
        manage_sources.main(
            ["enable", "licensed", "--runs-dir", str(runs_dir)]
        )

    now = datetime.now(timezone.utc)
    RightsLedger(settings.rights_ledger_path).add(
        RightsGrant(
            source_account="licensed",
            source_platform=Platform.TIKTOK,
            destination_platforms=frozenset({Platform.YOUTUBE_SHORTS}),
            licensor="Authorized rights holder",
            evidence_reference="agreement-2026-01",
            valid_from=now - timedelta(days=1),
            valid_until=now + timedelta(days=30),
            territories=frozenset({"worldwide"}),
            derivative_edits_allowed=True,
            commercial_use_allowed=True,
            audio_cleared=True,
            graphics_cleared=True,
        )
    )

    assert manage_sources.main(
        ["enable", "licensed", "--runs-dir", str(runs_dir)]
    ) == 0
    assert registry.get(
        "licensed",
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
    ).enabled is True


@pytest.mark.asyncio
async def test_three_irrelevant_probes_retire_prospect_from_refresh_rotation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(
        mock_mode=True,
        mock_scraper=False,
        tiktok_discovery_provider="yt_dlp",
        scraper_cache_dir=tmp_path / "cache",
        _env_file=None,
    )
    calls = 0

    class FakeScraper:
        def __init__(self, **kwargs: object) -> None:
            pass

        async def __aenter__(self) -> "FakeScraper":
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def fetch_recent_videos(
            self,
            account: str,
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            nonlocal calls
            calls += 1
            return [_asset(account, f"{account}-1", "Dexter television edit")]

    class FakeRights:
        def active_grant_for(self, **kwargs: object) -> None:
            return None

    monkeypatch.setattr(prospect_discovery, "ScraperService", FakeScraper)
    registry = SourceRegistry(settings, runs_dir=tmp_path / "runs")
    for _ in range(3):
        await prospect_discovery.discover_source_prospects(
            settings=settings,
            registry=registry,
            rights=FakeRights(),  # type: ignore[arg-type]
            accounts=("off_topic",),
            source=Platform.TIKTOK,
            destination=Platform.YOUTUBE_SHORTS,
        )

    result = await prospect_discovery.discover_source_prospects(
        settings=settings,
        registry=registry,
        rights=FakeRights(),  # type: ignore[arg-type]
        accounts=("off_topic",),
        source=Platform.TIKTOK,
        destination=Platform.YOUTUBE_SHORTS,
        minimum_interval_seconds=24 * 60 * 60,
    )

    assert calls == 3
    assert result["probed"] == 0
    assert result["retired_irrelevant"] == ["off_topic"]
    assert registry.list_prospects()[0].consecutive_irrelevant == 3
