"""Hermetic tests for dynamic rights-cleared source health selection."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import services.source_registry as source_registry
from config import Settings
from models import Platform
from services.source_registry import SCHEMA_VERSION, SourceRegistry


NOW = datetime(2026, 7, 26, 12, 0, tzinfo=timezone.utc)


def _registry(tmp_path: Path) -> SourceRegistry:
    settings = Settings(
        mock_mode=True,
        source_registry_path=tmp_path / "source_registry.sqlite",
        source_registry_probe_interval_seconds=3600,
        source_registry_unavailable_retry_seconds=3600,
        source_registry_irrelevant_retry_seconds=7200,
        _env_file=None,
    )
    return SourceRegistry(settings, runs_dir=tmp_path)


def test_registry_prioritizes_healthy_tennis_supply_and_is_private(
    tmp_path: Path,
) -> None:
    registry = _registry(tmp_path)
    registry.register_many(
        ["@First", "second"],
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        now=NOW,
    )
    registry.record_success(
        "first",
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        candidate_count=10,
        tennis_candidate_count=7,
        max_view_count=500_000,
        now=NOW,
    )

    assert registry.active_accounts(
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        now=NOW,
    ) == ["first", "second"]
    assert registry.path.stat().st_mode & 0o777 == 0o600
    assert registry.path.parent.stat().st_mode & 0o777 == 0o700


def test_irrelevant_and_unavailable_sources_return_only_after_backoff(
    tmp_path: Path,
) -> None:
    registry = _registry(tmp_path)
    registry.register_many(
        ["irrelevant", "missing"],
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        now=NOW,
    )
    registry.record_success(
        "irrelevant",
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        candidate_count=3,
        tennis_candidate_count=0,
        max_view_count=1_000,
        now=NOW,
    )
    registry.record_failure(
        "missing",
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        error_type="RuntimeError",
        now=NOW,
    )

    assert registry.active_accounts(
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        now=NOW + timedelta(minutes=30),
    ) == []
    assert set(
        registry.due_accounts(
            source_platform=Platform.TIKTOK,
            destination_platform=Platform.YOUTUBE_SHORTS,
            now=NOW + timedelta(hours=2),
            probe_interval_seconds=3600,
        )
    ) == {"irrelevant", "missing"}


def test_failure_backoff_grows_but_never_disables_source_permanently(
    tmp_path: Path,
) -> None:
    registry = _registry(tmp_path)
    registry.register_many(
        ["retryme"],
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        now=NOW,
    )
    registry.record_failure(
        "retryme",
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        error_type="TimeoutError",
        now=NOW,
    )
    registry.record_failure(
        "retryme",
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        error_type="TimeoutError",
        now=NOW + timedelta(hours=1),
    )

    health = registry.get(
        "retryme",
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
    )
    assert health is not None
    assert health.consecutive_failures == 2
    assert health.retry_after == NOW + timedelta(hours=3)


def test_host_block_backoff_stays_flat_and_is_not_reported_as_private(
    tmp_path: Path,
) -> None:
    """A bot-checked host must not bench a healthy profile for days."""

    registry = _registry(tmp_path)
    registry.register_many(
        ["blocked"],
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        now=NOW,
    )
    for hour in range(5):
        registry.record_failure(
            "blocked",
            source_platform=Platform.TIKTOK,
            destination_platform=Platform.YOUTUBE_SHORTS,
            error_type="provider_blocked",
            now=NOW + timedelta(hours=hour),
        )

    health = registry.get(
        "blocked",
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
    )
    assert health is not None
    assert health.consecutive_failures == 5
    assert health.reason_code == "provider_blocked"
    assert health.retry_after == NOW + timedelta(hours=4) + timedelta(
        seconds=registry.settings.source_registry_blocked_retry_seconds
    )


def test_starvation_probe_is_bounded_and_ignores_longer_normal_backoff(
    tmp_path: Path,
) -> None:
    registry = _registry(tmp_path)
    registry.register_many(
        ["older", "newer", "paused"],
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        now=NOW,
    )
    registry.record_failure(
        "older",
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        error_type="RuntimeError",
        now=NOW,
    )
    registry.record_success(
        "newer",
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        candidate_count=1,
        tennis_candidate_count=0,
        max_view_count=100,
        now=NOW + timedelta(minutes=30),
    )
    registry.record_failure(
        "paused",
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        error_type="RuntimeError",
        now=NOW,
    )
    registry.set_enabled(
        "paused",
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        enabled=False,
        now=NOW,
    )

    assert registry.starvation_probe_accounts(
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        now=NOW + timedelta(minutes=59),
        minimum_interval_seconds=3600,
    ) == []
    assert registry.starvation_probe_accounts(
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        now=NOW + timedelta(hours=2),
        minimum_interval_seconds=3600,
        limit=1,
    ) == ["older"]


def test_operator_disable_removes_source_without_deleting_health_history(
    tmp_path: Path,
) -> None:
    registry = _registry(tmp_path)
    registry.register_many(
        ["paused"],
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        now=NOW,
    )
    registry.record_success(
        "paused",
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        candidate_count=4,
        tennis_candidate_count=3,
        max_view_count=200_000,
        now=NOW,
    )
    registry.set_enabled(
        "paused",
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        enabled=False,
        now=NOW,
    )
    registry.register_many(
        ["paused"],
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        now=NOW + timedelta(minutes=1),
    )

    assert registry.active_accounts(
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        now=NOW,
    ) == []
    health = registry.get(
        "paused",
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
    )
    assert health is not None
    assert health.enabled is False
    assert health.tennis_candidate_count == 3


def test_reopening_the_registry_runs_no_schema_writes(
    tmp_path: Path,
    monkeypatch,
) -> None:
    registry = _registry(tmp_path)
    registry.register_many(
        ["first"],
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        now=NOW,
    )
    with sqlite3.connect(registry.path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION

    statements: list[str] = []
    real_connect = sqlite3.connect

    def _tracing_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        connection = real_connect(*args, **kwargs)  # type: ignore[arg-type]
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(source_registry.sqlite3, "connect", _tracing_connect)
    reopened = _registry(tmp_path)

    assert not any(
        "CREATE TABLE" in statement or "CREATE INDEX" in statement
        for statement in statements
    )
    assert reopened.active_accounts(
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        now=NOW,
    ) == ["first"]


def test_registry_refuses_an_unknown_schema_version(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    with sqlite3.connect(registry.path) as connection:
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")

    with pytest.raises(RuntimeError, match="unsupported source registry schema"):
        _registry(tmp_path)


def _fail(registry: SourceRegistry, account: str, error: str, at: datetime) -> None:
    registry.record_failure(
        account,
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        error_type=error,
        now=at,
    )


def _health(registry: SourceRegistry, account: str):
    health = registry.get(
        account,
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
    )
    assert health is not None
    return health


@pytest.mark.parametrize("error", ["provider_unavailable", "probe_timeout"])
def test_provider_faults_get_the_flat_host_backoff(tmp_path: Path, error: str) -> None:
    """Regression: an unrecognised TikTok refusal doubled up to 96 hours."""

    registry = _registry(tmp_path)
    registry.register_many(
        ["flaky"],
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        now=NOW,
    )
    for hour in range(4):
        _fail(registry, "flaky", error, NOW + timedelta(hours=hour))

    health = _health(registry, "flaky")
    assert health.consecutive_failures == 4
    assert health.retry_after == NOW + timedelta(hours=3) + timedelta(
        seconds=registry.settings.source_registry_blocked_retry_seconds
    )


def test_private_failure_after_blocks_starts_its_own_count(tmp_path: Path) -> None:
    """A run of blocks must not push a real private profile past the
    handle-drift threshold, where the crossing alert would never fire."""

    registry = _registry(tmp_path)
    registry.register_many(
        ["gone"],
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        now=NOW,
    )
    for hour in range(5):
        _fail(registry, "gone", "provider_blocked", NOW + timedelta(hours=hour))
    _fail(registry, "gone", "profile_restricted", NOW + timedelta(hours=6))

    health = _health(registry, "gone")
    assert health.consecutive_failures == 1
    assert health.reason_code == "profile_restricted"
    assert health.retry_after == NOW + timedelta(hours=6) + timedelta(
        seconds=registry.settings.source_registry_unavailable_retry_seconds
    )


def test_block_after_profile_failures_is_not_a_third_profile_failure(
    tmp_path: Path,
) -> None:
    registry = _registry(tmp_path)
    registry.register_many(
        ["mixed"],
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        now=NOW,
    )
    _fail(registry, "mixed", "profile_empty", NOW)
    _fail(registry, "mixed", "profile_empty", NOW + timedelta(hours=1))
    _fail(registry, "mixed", "provider_blocked", NOW + timedelta(hours=2))

    health = _health(registry, "mixed")
    assert health.consecutive_failures == 1
    assert health.reason_code == "provider_blocked"
