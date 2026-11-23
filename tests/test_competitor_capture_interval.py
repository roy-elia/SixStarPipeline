"""Tests that a scheduled capture skips itself while the ledger is still fresh."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from config import Settings
from services.competitor_intelligence import (
    CompetitorIntelligenceStore,
    CompetitorVideo,
)


NOW = datetime(2026, 8, 16, 12, 0, tzinfo=timezone.utc)


@pytest.fixture()
def store(tmp_path) -> CompetitorIntelligenceStore:
    return CompetitorIntelligenceStore(
        settings=Settings(
            competitor_intelligence_ledger_path=tmp_path / "competitor.sqlite",
            mock_mode=True,
            _env_file=None,
        )
    )


def _video(video_id: str) -> CompetitorVideo:
    return CompetitorVideo(
        video_id=video_id,
        channel_id="UC123",
        channel_title="Peer AEP",
        channel_followers=2000,
        title="Alcaraz rally",
        description="",
        tags=(),
        duration_seconds=32.0,
        view_count=1000,
        like_count=10,
        comment_count=1,
        published_on="20260815",
    )


def test_an_empty_ledger_has_never_been_captured(store) -> None:
    assert store.last_captured_at() is None


def test_the_newest_observation_is_what_freshness_is_measured_from(store) -> None:
    store.record(_video("a"), observed_at=NOW - timedelta(hours=30))
    store.record(_video("b"), observed_at=NOW - timedelta(hours=2))

    assert store.last_captured_at() == NOW - timedelta(hours=2)


def test_a_fresh_ledger_is_not_due_for_recapture(store) -> None:
    """The supervisor cycles every 15 minutes; the niche does not."""

    store.record(_video("a"), observed_at=NOW - timedelta(hours=2))

    assert store.is_capture_due(max_age_hours=24, now=NOW) is False


def test_a_stale_ledger_is_due(store) -> None:
    store.record(_video("a"), observed_at=NOW - timedelta(hours=30))

    assert store.is_capture_due(max_age_hours=24, now=NOW) is True


def test_an_empty_ledger_is_always_due(store) -> None:
    assert store.is_capture_due(max_age_hours=24, now=NOW) is True


def test_no_max_age_means_always_due_so_manual_runs_are_unaffected(store) -> None:
    """A human typing the command means it now, whatever the ledger says."""

    store.record(_video("a"), observed_at=NOW)

    assert store.is_capture_due(max_age_hours=None, now=NOW) is True


def test_the_worker_accepts_a_max_age_and_defaults_to_none() -> None:
    """No flag means a manual run, which must never be skipped."""

    import competitor_worker

    assert competitor_worker.parse_args([]).max_age_hours is None
    assert competitor_worker.parse_args(["--max-age-hours", "24"]).max_age_hours == 24.0


def test_a_negative_max_age_is_rejected() -> None:
    import competitor_worker

    with pytest.raises(SystemExit):
        competitor_worker.parse_args(["--max-age-hours", "-1"])


@pytest.mark.asyncio
async def test_a_scheduled_run_skips_a_fresh_ledger_without_fetching(
    tmp_path, monkeypatch, capsys
) -> None:
    """This is what makes it safe to call every supervisor cycle."""

    import competitor_worker

    settings = Settings(
        competitor_intelligence_ledger_path=tmp_path / "competitor.sqlite",
        competitor_intelligence_enabled=True,
        competitor_intelligence_channels="@peer",
        mock_mode=True,
        _env_file=None,
    )
    monkeypatch.setattr(competitor_worker, "get_settings", lambda: settings)
    CompetitorIntelligenceStore(settings=settings).record(
        _video("a"), observed_at=datetime.now(timezone.utc)
    )

    def explode(*_args, **_kwargs):
        raise AssertionError("a fresh ledger must not trigger a fetch")

    monkeypatch.setattr(
        competitor_worker.CompetitorIntelligenceService, "capture", explode
    )

    exit_code = await competitor_worker.run(
        competitor_worker.parse_args(["--max-age-hours", "24"])
    )

    assert exit_code == 0
    assert "skip" in capsys.readouterr().out.casefold()


def test_a_failed_capture_still_waits_out_the_interval(store) -> None:
    """Regression: on the Oracle VM every channel failed, the ledger never got
    a newer observation, and capture re-ran all 17 TikTok fetches every
    15-minute cycle from the same blocked IP."""

    store.record(_video("a"), observed_at=NOW - timedelta(days=3))
    store.record_attempt(attempted_at=NOW - timedelta(hours=1))

    assert store.is_capture_due(max_age_hours=24, now=NOW) is False
    assert store.is_capture_due(max_age_hours=24, now=NOW + timedelta(hours=24)) is True


def test_only_the_latest_attempt_is_kept(store) -> None:
    store.record_attempt(attempted_at=NOW - timedelta(hours=5))
    store.record_attempt(attempted_at=NOW - timedelta(hours=1))

    assert store.last_attempted_at() == NOW - timedelta(hours=1)


@pytest.mark.asyncio
async def test_capture_records_an_attempt_even_when_every_channel_fails(
    tmp_path,
) -> None:
    from services.competitor_intelligence import CompetitorIntelligenceService

    settings = Settings(
        competitor_intelligence_ledger_path=tmp_path / "competitor.sqlite",
        mock_mode=True,
        _env_file=None,
    )
    service = CompetitorIntelligenceService(settings=settings)

    async def blocked(handle: str):
        raise RuntimeError("competitor metadata capture failed")

    service._fetch_channel = blocked  # type: ignore[method-assign]
    summary = await service.capture(channels=["peer_a", "peer_b"], now=NOW)

    assert summary.channels_captured == 0
    store = CompetitorIntelligenceStore(settings=settings)
    assert store.last_attempted_at() == NOW
    assert store.is_capture_due(max_age_hours=24, now=NOW + timedelta(hours=1)) is False
