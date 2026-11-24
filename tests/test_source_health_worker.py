"""Tests for free, rights-gated source health refreshes."""

from __future__ import annotations

import json

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import source_health_worker
from config import Settings
from models import Platform, SourceVideoAsset
from services.scraper import TikTokProfileEmptyError
from services.source_registry import SourceRegistry


def _asset(account: str, source_id: str, transcript: str) -> SourceVideoAsset:
    return SourceVideoAsset(
        platform=Platform.TIKTOK,
        origin_account=account,
        video_url=f"https://www.tiktok.com/@{account}/video/{source_id}",
        source_id=source_id,
        duration_seconds=36,
        view_count=100_000,
        like_count=10_000,
        comment_count=100,
        save_count=0,
        audio_id=source_id,
        raw_transcript=transcript,
    )


@pytest.mark.asyncio
async def test_worker_records_healthy_irrelevant_and_unavailable_profiles(
    tmp_path: Path,
    monkeypatch,
) -> None:
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    settings = Settings(
        mock_mode=True,
        source_registry_enabled=True,
        source_registry_path=runs_dir / "source_registry.sqlite",
        tiktok_discovery_provider="yt_dlp",
        approved_source_accounts="healthy,irrelevant,missing",
        _env_file=None,
    )

    class FakeRights:
        def __init__(self, path: Path) -> None:
            pass

        @classmethod
        def from_settings(cls, settings: object) -> FakeRights:
            return cls(Path("unused"))

        def active_grant_for(self, **kwargs: object) -> object:
            return object()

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
            if account == "missing":
                raise TikTokProfileEmptyError(
                    "provider detail must not be persisted"
                )
            transcript = (
                "Alcaraz wins an impossible rally"
                if account == "healthy"
                else "Dexter television edit"
            )
            return [_asset(account, f"{account}-1", transcript)]

    monkeypatch.setattr(source_health_worker, "get_settings", lambda: settings)
    monkeypatch.setattr(source_health_worker, "RightsLedger", FakeRights)
    monkeypatch.setattr(source_health_worker, "ScraperService", FakeScraper)

    result = await source_health_worker.main(
        (
            "--source",
            "tiktok",
            "--destination",
            "youtube_shorts",
            "--runs-dir",
            str(runs_dir),
            "--accounts",
            "healthy",
            "irrelevant",
            "missing",
        )
    )

    assert result == 0
    records = SourceRegistry(settings, runs_dir=runs_dir).list_health()
    assert {record.account: record.health_state for record in records} == {
        "healthy": "healthy",
        "irrelevant": "irrelevant",
        "missing": "unavailable",
    }
    missing = next(record for record in records if record.account == "missing")
    assert missing.last_error_type == "profile_empty"
    assert missing.reason_code == "profile_empty"


def test_source_health_uses_bounded_fallback_reason_for_unknown_errors() -> None:
    assert (
        source_health_worker._failure_reason_code(
            RuntimeError("provider detail must not be persisted")
        )
        == "provider_unavailable"
    )


@pytest.mark.asyncio
async def test_worker_reprobes_one_cooled_profile_when_queue_is_starved(
    tmp_path: Path,
    monkeypatch,
) -> None:
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    settings = Settings(
        mock_mode=True,
        source_registry_enabled=True,
        source_registry_path=runs_dir / "source_registry.sqlite",
        source_registry_unavailable_retry_seconds=6 * 60 * 60,
        source_registry_starvation_probe_interval_seconds=60 * 60,
        source_registry_starvation_probe_limit=1,
        candidate_queue_target_depth=2,
        tiktok_discovery_provider="yt_dlp",
        approved_source_accounts="older,newer",
        _env_file=None,
    )
    registry = SourceRegistry(settings, runs_dir=runs_dir)
    now = datetime.now(timezone.utc)
    registry.register_many(
        ["older", "newer"],
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        now=now - timedelta(hours=3),
    )
    registry.record_failure(
        "older",
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        error_type="RuntimeError",
        now=now - timedelta(hours=2),
    )
    registry.record_failure(
        "newer",
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        error_type="RuntimeError",
        now=now - timedelta(minutes=90),
    )
    probed: list[str] = []

    class FakeRights:
        def __init__(self, path: Path) -> None:
            pass

        @classmethod
        def from_settings(cls, settings: object) -> FakeRights:
            return cls(Path("unused"))

        def active_grant_for(self, **kwargs: object) -> object:
            return object()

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
            probed.append(account)
            return [_asset(account, f"{account}-1", "Alcaraz wins a full rally")]

    monkeypatch.setattr(source_health_worker, "get_settings", lambda: settings)
    monkeypatch.setattr(source_health_worker, "RightsLedger", FakeRights)
    monkeypatch.setattr(source_health_worker, "ScraperService", FakeScraper)

    result = await source_health_worker.main(
        (
            "--source",
            "tiktok",
            "--destination",
            "youtube_shorts",
            "--runs-dir",
            str(runs_dir),
            "--accounts",
            "older",
            "newer",
        )
    )

    assert result == 0
    assert probed == ["older"]
    older = SourceRegistry(settings, runs_dir=runs_dir).get(
        "older",
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
    )
    assert older is not None
    assert older.health_state == "healthy"


def test_handle_drift_alerts_once_on_the_threshold_crossing() -> None:
    """A renamed or emptied handle is otherwise silent.

    The account stays configured and quarantined and the route simply runs on
    fewer sources, which is exactly how three wrong handles went unnoticed.
    Alerting on the crossing fires once per drift event rather than every probe.
    """

    from source_health_worker import (
        HANDLE_DRIFT_FAILURE_THRESHOLD,
        _handle_drift_accounts,
    )

    class _Health:
        def __init__(self, account, reason, failures, enabled=True):
            self.account = account
            self.reason_code = reason
            self.consecutive_failures = failures
            self.enabled = enabled

    health = [
        _Health("example_creator_b", "profile_empty", HANDLE_DRIFT_FAILURE_THRESHOLD),
        _Health("example_creator_l", "profile_restricted", HANDLE_DRIFT_FAILURE_THRESHOLD),
        # Below the threshold: a transient blip must stay quiet.
        _Health("example_creator_d", "profile_empty", HANDLE_DRIFT_FAILURE_THRESHOLD - 1),
        # Already alerted on a previous cycle.
        _Health("stale", "profile_empty", HANDLE_DRIFT_FAILURE_THRESHOLD + 1),
        # Not a handle-drift reason.
        _Health("slow", "probe_timeout", HANDLE_DRIFT_FAILURE_THRESHOLD),
        # Disabled accounts are not the operator's problem.
        _Health("off", "profile_empty", HANDLE_DRIFT_FAILURE_THRESHOLD, enabled=False),
    ]
    probed = ["example_creator_b", "example_creator_l", "example_creator_d", "stale", "slow", "off"]

    assert _handle_drift_accounts(health, probed) == [
        ("example_creator_b", "profile_empty"),
        ("example_creator_l", "profile_restricted"),
    ]


def test_handle_drift_ignores_accounts_not_probed_this_cycle() -> None:
    """Only a probe that just happened can be a crossing."""

    from source_health_worker import (
        HANDLE_DRIFT_FAILURE_THRESHOLD,
        _handle_drift_accounts,
    )

    class _Health:
        account = "example_creator_b"
        reason_code = "profile_empty"
        consecutive_failures = HANDLE_DRIFT_FAILURE_THRESHOLD
        enabled = True

    assert _handle_drift_accounts([_Health()], []) == []


def test_handle_drift_counts_a_host_block_only_when_another_profile_listed() -> None:
    """A bot-checked host must not page the operator about renamed handles.

    "No profile data" is also what a renamed handle returns, so once another
    profile listed fine in the same run the alert still fires as before.
    """

    from source_health_worker import (
        HANDLE_DRIFT_FAILURE_THRESHOLD,
        _handle_drift_accounts,
    )

    class _Health:
        def __init__(self, account: str) -> None:
            self.account = account
            self.reason_code = "provider_blocked"
            self.consecutive_failures = HANDLE_DRIFT_FAILURE_THRESHOLD
            self.enabled = True

    health = [_Health("renamed")]

    assert _handle_drift_accounts(health, ["renamed"]) == []
    assert _handle_drift_accounts(health, ["renamed"], ["renamed"]) == []
    assert _handle_drift_accounts(health, ["renamed", "healthy"], ["healthy"]) == [
        ("renamed", "provider_blocked")
    ]


def _block_settings(runs_dir: Path, tmp_path: Path, accounts: str) -> Settings:
    return Settings(
        mock_mode=True,
        mock_scraper=False,
        source_registry_enabled=True,
        source_registry_path=runs_dir / "source_registry.sqlite",
        tiktok_discovery_provider="yt_dlp",
        tiktok_local_profile_attempts=2,
        scraper_cache_dir=tmp_path / "scraper-cache",
        approved_source_accounts=accounts,
        _env_file=None,
    )


def _patch_block_worker(
    monkeypatch,
    settings: Settings,
    fetch,
) -> list[tuple[str, str]]:
    from services.scraper import ScraperService

    class FakeRights:
        def __init__(self, path: Path) -> None:
            pass

        @classmethod
        def from_settings(cls, settings: object) -> FakeRights:
            return cls(Path("unused"))

        def active_grant_for(self, **kwargs: object) -> object:
            return object()

    alerts: list[tuple[str, str]] = []
    monkeypatch.setattr(source_health_worker, "get_settings", lambda: settings)
    monkeypatch.setattr(source_health_worker, "RightsLedger", FakeRights)
    monkeypatch.setattr(ScraperService, "_fetch_local_tiktok_cached", fetch)
    monkeypatch.setattr(
        source_health_worker,
        "default_scheduler_notifier",
        lambda _settings: lambda kind, message: alerts.append((kind, message)),
    )
    return alerts


_BLOCK_OUTPUT = (
    b"ERROR: [TikTok:user] blocked: Unable to extract secondary user ID. If you "
    b"are able to get the channel_id from a video posted by this user"
)


@pytest.mark.asyncio
async def test_worker_retries_a_tiktok_block_within_the_same_probe(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Regression: one bot-checked request quarantined a healthy profile."""

    from services.scraper import ScraperService

    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    settings = _block_settings(runs_dir, tmp_path, "flaky")
    calls: list[str] = []

    async def fetch(self, account: str) -> list[SourceVideoAsset]:
        calls.append(account)
        if len(calls) == 1:
            raise ScraperService._tiktok_profile_discovery_error(_BLOCK_OUTPUT)
        return [_asset(account, f"{account}-1", "Alcaraz wins a full rally")]

    alerts = _patch_block_worker(monkeypatch, settings, fetch)

    result = await source_health_worker.main(
        (
            "--source",
            "tiktok",
            "--destination",
            "youtube_shorts",
            "--runs-dir",
            str(runs_dir),
            "--accounts",
            "flaky",
        )
    )

    assert result == 0
    assert calls == ["flaky", "flaky"]
    health = SourceRegistry(settings, runs_dir=runs_dir).get(
        "flaky",
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
    )
    assert health is not None
    assert health.health_state == "healthy"
    assert health.consecutive_failures == 0
    assert alerts == []


@pytest.mark.asyncio
async def test_persistent_tiktok_block_is_not_recorded_as_private_or_renamed(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Regression: a blocked VM recorded profile_restricted and would page
    the operator to check for a renamed handle on the third probe."""

    from services.scraper import ScraperService

    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    settings = _block_settings(runs_dir, tmp_path, "blocked")
    registry = SourceRegistry(settings, runs_dir=runs_dir)
    now = datetime.now(timezone.utc)
    registry.register_many(
        ["blocked"],
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        now=now - timedelta(hours=4),
    )
    for hours_ago in (3, 2):
        registry.record_failure(
            "blocked",
            source_platform=Platform.TIKTOK,
            destination_platform=Platform.YOUTUBE_SHORTS,
            error_type="provider_blocked",
            now=now - timedelta(hours=hours_ago),
        )
    calls: list[str] = []

    async def fetch(self, account: str) -> list[SourceVideoAsset]:
        calls.append(account)
        raise ScraperService._tiktok_profile_discovery_error(_BLOCK_OUTPUT)

    alerts = _patch_block_worker(monkeypatch, settings, fetch)

    result = await source_health_worker.main(
        (
            "--source",
            "tiktok",
            "--destination",
            "youtube_shorts",
            "--runs-dir",
            str(runs_dir),
            "--accounts",
            "blocked",
        )
    )

    assert result == source_health_worker.EXIT_NO_ACTIVE_SOURCES
    assert calls == ["blocked", "blocked"]
    health = SourceRegistry(settings, runs_dir=runs_dir).get(
        "blocked",
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
    )
    assert health is not None
    assert health.health_state == "unavailable"
    assert health.reason_code == "provider_blocked"
    assert (
        health.consecutive_failures
        == source_health_worker.HANDLE_DRIFT_FAILURE_THRESHOLD
    )
    assert alerts == []


@pytest.mark.asyncio
async def test_worker_reports_this_cycles_probe_outcomes(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    """reason_counts is standing state; the cycle's own results must be
    visible separately so a fresh block is distinguishable from an old one."""

    from services.scraper import ScraperService

    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    settings = _block_settings(runs_dir, tmp_path, "good,blocked")

    async def fetch(self, account: str) -> list[SourceVideoAsset]:
        if account == "blocked":
            raise ScraperService._tiktok_profile_discovery_error(_BLOCK_OUTPUT)
        return [_asset(account, f"{account}-1", "Alcaraz wins a full rally")]

    _patch_block_worker(monkeypatch, settings, fetch)
    capsys.readouterr()

    result = await source_health_worker.main(
        (
            "--source",
            "tiktok",
            "--destination",
            "youtube_shorts",
            "--runs-dir",
            str(runs_dir),
            "--accounts",
            "good",
            "blocked",
        )
    )

    assert result == 0
    report = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert report["probe_outcomes"] == {"listed": 1, "provider_blocked": 1}
    assert report["blocked_accounts"] == ["blocked"]


def _seed_two_restricted_failures(settings: Settings, runs_dir: Path) -> None:
    registry = SourceRegistry(settings, runs_dir=runs_dir)
    now = datetime.now(timezone.utc)
    registry.register_many(
        ["gone"],
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        now=now - timedelta(hours=4),
    )
    for hours_ago in (3, 2):
        registry.record_failure(
            "gone",
            source_platform=Platform.TIKTOK,
            destination_platform=Platform.YOUTUBE_SHORTS,
            error_type="profile_restricted",
            now=now - timedelta(hours=hours_ago),
        )


async def _restricted_fetch(self, account: str) -> list[SourceVideoAsset]:
    from services.scraper import TikTokProfileRestrictedError

    raise TikTokProfileRestrictedError("private")


_GONE_ARGS = (
    "--source",
    "tiktok",
    "--destination",
    "youtube_shorts",
    "--runs-dir",
    "{runs}",
    "--accounts",
    "gone",
)


@pytest.mark.asyncio
async def test_handle_drift_alert_is_sent_from_inside_the_workers_event_loop(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Regression: the real notifier called asyncio.run inside the worker's
    running loop, raised RuntimeError, and the worker exited 1. The supervisor
    then reported "Source health refresh failed" and skipped discovery, and the
    drift alert itself was never sent."""

    import services.telegram as telegram

    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    settings = _block_settings(runs_dir, tmp_path, "gone")
    _seed_two_restricted_failures(settings, runs_dir)
    _patch_block_worker(monkeypatch, settings, _restricted_fetch)
    sent: list[str] = []

    async def fake_send(event, *, settings):  # noqa: ANN001
        sent.append(event.message if hasattr(event, "message") else str(event))

    monkeypatch.setattr(telegram, "send_grouped_event_alert", fake_send)
    monkeypatch.setattr(
        source_health_worker,
        "default_scheduler_notifier",
        telegram.default_scheduler_notifier,
    )

    result = await source_health_worker.main(
        tuple(arg.format(runs=runs_dir) for arg in _GONE_ARGS)
    )

    assert result == source_health_worker.EXIT_NO_ACTIVE_SOURCES
    assert len(sent) == 1
    assert "gone" in sent[0]


@pytest.mark.asyncio
async def test_a_failed_drift_alert_does_not_fail_the_refresh(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    settings = _block_settings(runs_dir, tmp_path, "gone")
    _seed_two_restricted_failures(settings, runs_dir)
    _patch_block_worker(monkeypatch, settings, _restricted_fetch)

    def broken_notifier(_settings):  # noqa: ANN001
        def notify(kind: str, message: str) -> None:
            raise RuntimeError("telegram is down")

        return notify

    monkeypatch.setattr(
        source_health_worker, "default_scheduler_notifier", broken_notifier
    )

    result = await source_health_worker.main(
        tuple(arg.format(runs=runs_dir) for arg in _GONE_ARGS)
    )

    assert result == source_health_worker.EXIT_NO_ACTIVE_SOURCES
    assert "drift alert was not sent: RuntimeError" in capsys.readouterr().err
