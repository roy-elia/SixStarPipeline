"""Hermetic tests for the budget-aware scheduler pre-gate and notifying runner.

Every test injects a fixed clock, a list-appending notify hook, a ``posts_today``
counter, and a fake ``run`` callable, so no real timers, network, subprocess, or
paid calls are exercised.
"""

from __future__ import annotations

import json
import signal
from datetime import datetime, time, timezone
from decimal import Decimal

import pytest

import scheduler
from config import Settings
from models import Platform, PipelineStage
from services.run_budget import (
    BudgetAmounts,
    BudgetExceeded,
    DailyCeilings,
    RunBudget,
)


NOW = datetime(2026, 7, 12, 15, 30, tzinfo=timezone.utc)


def _config(tmp_path, **overrides) -> scheduler.SchedulerConfig:
    params = dict(
        once=True,
        dry_run=False,
        interval_seconds=60.0,
        jitter_seconds=0.0,
        timeout_seconds=10.0,
        terminate_grace_seconds=1.0,
        lock_path=tmp_path / "scheduler.lock",
        runs_dir=tmp_path,
        pipeline_args=("--accounts", "example_creator_b"),
        reservation=BudgetAmounts(scraper_usd="0.05", scraper_runs=1, renders=1),
        runs_per_day=1,
        max_posts_per_destination=2,
        post_destination=Platform.TIKTOK,
        budget_db_path=tmp_path / "run_budget.sqlite",
        # Off unless a test is about it. The gate reads the host's real load
        # average, so leaving it on makes every gate assertion below depend on
        # how busy the machine happens to be - and running this suite is itself
        # enough load to trip it.
        resource_preflight_enabled=False,
    )
    params.update(overrides)
    return scheduler.SchedulerConfig(**params)


def _budget(tmp_path, now=NOW, **ceilings) -> RunBudget:
    values = dict(scraper_usd="1.00", scraper_runs=4, renders=3, publish_attempts=2)
    values.update(ceilings)
    return RunBudget(tmp_path / "b.sqlite", DailyCeilings(**values), clock=lambda: now)


def _recorder():
    alerts: list[tuple[str, str]] = []

    def notify(kind: str, message: str) -> None:
        alerts.append((kind, message))

    return alerts, notify


def _fail_run(_config, _budget) -> int:
    raise AssertionError("run must not be called when the pre-gate blocks the cycle")


def test_sleep_resistant_command_wraps_active_cycle_on_macos(tmp_path) -> None:
    caffeinate = tmp_path / "caffeinate"
    caffeinate.write_text("#!/bin/sh\n", encoding="utf-8")
    caffeinate.chmod(0o700)

    command = scheduler.sleep_resistant_command(
        ["python", "run_pipeline.py"],
        platform="darwin",
        caffeinate_path=caffeinate,
    )

    assert command == [str(caffeinate), "-i", "python", "run_pipeline.py"]


# --------------------------------------------------------------------------- #
# evaluate_cycle (the free local pre-gate)
# --------------------------------------------------------------------------- #


def test_evaluate_cycle_skips_when_daily_cadence_met(tmp_path) -> None:
    budget = _budget(tmp_path)
    reservation = budget.reserve(BudgetAmounts(scraper_runs=1))
    budget.commit(reservation.reservation_id)
    config = _config(tmp_path, runs_per_day=1)

    decision = scheduler.evaluate_cycle(
        config,
        budget,
        posts_today=lambda dest, since: 0,
        now=NOW,
    )

    assert decision.should_run is False
    assert decision.reason == "cadence_met"
    assert decision.alert is False
    assert decision.exit_code == 0


def test_daily_post_goal_retries_after_prior_discovery_without_a_post(tmp_path) -> None:
    budget = _budget(tmp_path)
    reservation = budget.reserve(BudgetAmounts(scraper_runs=1))
    budget.commit(reservation.reservation_id)
    config = _config(
        tmp_path,
        retry_until_post=True,
        max_posts_per_destination=1,
    )

    decision = scheduler.evaluate_cycle(
        config,
        budget,
        posts_today=lambda dest, since: 0,
        now=NOW,
    )

    assert decision.should_run is True
    assert decision.reason == "ok"


def test_daily_post_goal_stops_after_successful_destination_post(tmp_path) -> None:
    config = _config(
        tmp_path,
        retry_until_post=True,
        max_posts_per_destination=1,
    )

    decision = scheduler.evaluate_cycle(
        config,
        _budget(tmp_path),
        posts_today=lambda dest, since: 1,
        now=NOW,
    )

    assert decision.should_run is False
    assert decision.reason == "frequency_capped"


def test_youtube_daily_post_goal_requires_free_local_discovery(tmp_path) -> None:
    invocation = scheduler.PipelineInvocation(
        pipeline_args=(
            "--route",
            "tiktok_to_youtube",
            "--accounts",
            "example_creator_e",
        ),
        discovery_targets=("example_creator_e",),
        source=Platform.TIKTOK,
        destination=Platform.YOUTUBE_SHORTS,
        runs_dir=tmp_path,
        budget_db_path=tmp_path / "run_budget.sqlite",
    )
    local = Settings(
        mock_mode=True,
        scheduler_youtube_daily_post_goal_enabled=True,
        tiktok_discovery_provider="yt_dlp",
        youtube_privacy_status="public",
        allow_public_posts=True,
        _env_file=None,
    )
    paid = local.model_copy(update={"tiktok_discovery_provider": "configured"})
    private = local.model_copy(update={"youtube_privacy_status": "private"})

    assert scheduler._youtube_daily_post_goal_enabled(local, invocation) is True
    with pytest.raises(ValueError, match="paid fallback disabled"):
        scheduler._youtube_daily_post_goal_enabled(paid, invocation)
    with pytest.raises(ValueError, match="YOUTUBE_PRIVACY_STATUS=public"):
        scheduler._youtube_daily_post_goal_enabled(private, invocation)


def test_registry_invocation_replaces_quarantined_static_accounts(tmp_path) -> None:
    from services.source_registry import SourceRegistry

    settings = Settings(
        mock_mode=True,
        source_registry_enabled=True,
        tiktok_discovery_provider="yt_dlp",
        source_registry_path=tmp_path / "source_registry.sqlite",
        _env_file=None,
    )
    invocation = scheduler.resolve_pipeline_invocation(
        (
            "--route",
            "tiktok_to_youtube",
            "--discovery-mode",
            "profiles",
            "--accounts",
            "healthy",
            "irrelevant",
            "--runs-dir",
            str(tmp_path),
        )
    )
    registry = SourceRegistry(settings, runs_dir=tmp_path)
    registry.register_many(
        invocation.discovery_targets,
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        now=NOW,
    )
    registry.record_success(
        "healthy",
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        candidate_count=2,
        tennis_candidate_count=2,
        max_view_count=100_000,
        now=NOW,
    )
    registry.record_success(
        "irrelevant",
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        candidate_count=2,
        tennis_candidate_count=0,
        max_view_count=10_000,
        now=NOW,
    )

    resolved = scheduler.resolve_registry_invocation(
        invocation,
        settings,
        now=NOW,
    )

    assert resolved.discovery_targets == ("healthy",)
    assert "irrelevant" not in resolved.pipeline_args


def test_tiktok_daily_post_goal_requires_public_audited_free_route(tmp_path) -> None:
    invocation = scheduler.PipelineInvocation(
        pipeline_args=(
            "--route",
            "youtube_to_tiktok",
            "--accounts",
            "example_creator_b",
        ),
        discovery_targets=("example_creator_b",),
        source=Platform.YOUTUBE_SHORTS,
        destination=Platform.TIKTOK,
        runs_dir=tmp_path,
        budget_db_path=tmp_path / "run_budget.sqlite",
    )
    public = Settings(
        mock_mode=True,
        scheduler_tiktok_daily_post_goal_enabled=True,
        youtube_discovery_provider="yt_dlp",
        tiktok_publish_enabled=True,
        tiktok_post_options_confirmed=True,
        tiktok_client_audited=True,
        tiktok_privacy_level="PUBLIC_TO_EVERYONE",
        allow_public_posts=True,
        _env_file=None,
    )
    private = public.model_copy(update={"tiktok_privacy_level": "SELF_ONLY"})
    paid = public.model_copy(update={"youtube_discovery_provider": "configured"})

    assert scheduler._daily_post_goal_enabled(public, invocation) is True
    with pytest.raises(ValueError, match="TIKTOK_PRIVACY_LEVEL"):
        scheduler._daily_post_goal_enabled(private, invocation)
    with pytest.raises(ValueError, match="paid fallback disabled"):
        scheduler._daily_post_goal_enabled(paid, invocation)


def test_destination_daily_goals_are_independent(tmp_path) -> None:
    youtube_invocation = scheduler.PipelineInvocation(
        pipeline_args=("--route", "tiktok_to_youtube", "--accounts", "example_creator_e"),
        discovery_targets=("example_creator_e",),
        source=Platform.TIKTOK,
        destination=Platform.YOUTUBE_SHORTS,
        runs_dir=tmp_path,
        budget_db_path=tmp_path / "run_budget.sqlite",
    )
    tiktok_invocation = scheduler.PipelineInvocation(
        pipeline_args=("--route", "youtube_to_tiktok", "--accounts", "example_creator_b"),
        discovery_targets=("example_creator_b",),
        source=Platform.YOUTUBE_SHORTS,
        destination=Platform.TIKTOK,
        runs_dir=tmp_path,
        budget_db_path=tmp_path / "run_budget.sqlite",
    )
    settings = Settings(
        mock_mode=True,
        scheduler_youtube_daily_post_goal_enabled=True,
        scheduler_tiktok_daily_post_goal_enabled=False,
        tiktok_discovery_provider="yt_dlp",
        youtube_privacy_status="public",
        allow_public_posts=True,
        _env_file=None,
    )

    assert scheduler._daily_post_goal_enabled(settings, youtube_invocation) is True
    assert scheduler._daily_post_goal_enabled(settings, tiktok_invocation) is False


def test_evaluate_cycle_runs_inside_local_audience_window(tmp_path) -> None:
    config = _config(
        tmp_path,
        posting_window_enabled=True,
        posting_timezone="Asia/Nicosia",
        posting_window_start=time(17, 0),
        posting_window_end=time(20, 0),
    )

    decision = scheduler.evaluate_cycle(
        config,
        _budget(tmp_path),
        posts_today=lambda dest, since: 0,
        now=datetime(2026, 7, 12, 15, 30, tzinfo=timezone.utc),
    )

    assert decision.should_run is True
    assert decision.reason == "ok"


def test_evaluate_cycle_uses_the_local_weekday_audience_window(tmp_path) -> None:
    config = _config(
        tmp_path,
        posting_window_enabled=True,
        posting_timezone="America/Toronto",
        posting_window_start=time(8, 0),
        posting_window_end=time(14, 0),
        posting_windows_by_weekday={
            0: (time(10, 0), time(11, 0)),
            6: (time(8, 0), time(14, 0)),
        },
    )

    sunday = scheduler.evaluate_cycle(
        config,
        _budget(tmp_path),
        posts_today=lambda destination, since: 0,
        now=datetime(2026, 7, 12, 12, 30, tzinfo=timezone.utc),
    )
    monday_early = scheduler.evaluate_cycle(
        config,
        _budget(tmp_path),
        posts_today=lambda destination, since: 0,
        now=datetime(2026, 7, 13, 13, 30, tzinfo=timezone.utc),
    )
    monday_open = scheduler.evaluate_cycle(
        config,
        _budget(tmp_path),
        posts_today=lambda destination, since: 0,
        now=datetime(2026, 7, 13, 14, 30, tzinfo=timezone.utc),
    )

    assert sunday.should_run is True
    assert monday_early.reason == "posting_window_closed"
    assert "10:00-11:00" in monday_early.message
    assert monday_open.should_run is True


def test_evaluate_cycle_uses_montreal_after_timezone_transition(tmp_path) -> None:
    config = _config(
        tmp_path,
        posting_window_enabled=True,
        posting_timezone="Asia/Nicosia",
        posting_timezone_after_transition="America/Toronto",
        posting_timezone_transition_at=datetime(
            2026,
            8,
            25,
            4,
            0,
            tzinfo=timezone.utc,
        ),
        posting_window_start=time(17, 0),
        posting_window_end=time(20, 0),
    )

    before = scheduler.evaluate_cycle(
        config,
        _budget(tmp_path),
        posts_today=lambda destination, since: 0,
        now=datetime(2026, 8, 24, 15, 30, tzinfo=timezone.utc),
    )
    after = scheduler.evaluate_cycle(
        config,
        _budget(tmp_path, now=datetime(2026, 8, 25, 21, 30, tzinfo=timezone.utc)),
        posts_today=lambda destination, since: 0,
        now=datetime(2026, 8, 25, 21, 30, tzinfo=timezone.utc),
    )

    assert before.should_run is True
    assert after.should_run is True


def test_montreal_daily_cap_uses_local_midnight(tmp_path) -> None:
    observed_since: list[datetime] = []
    config = _config(
        tmp_path,
        posting_window_enabled=True,
        posting_timezone="America/Toronto",
        posting_window_start=time(17, 0),
        posting_window_end=time(20, 0),
    )

    decision = scheduler.evaluate_cycle(
        config,
        _budget(tmp_path, now=datetime(2026, 11, 2, 22, 30, tzinfo=timezone.utc)),
        posts_today=lambda destination, since: observed_since.append(since) or 0,
        now=datetime(2026, 11, 2, 22, 30, tzinfo=timezone.utc),
    )

    assert decision.should_run is True
    assert observed_since == [
        datetime(2026, 11, 2, 5, 0, tzinfo=timezone.utc)
    ]


def test_candidate_queue_prepares_before_publication_window(tmp_path) -> None:
    config = _config(
        tmp_path,
        posting_window_enabled=True,
        posting_timezone="Asia/Nicosia",
        posting_window_start=time(17, 0),
        posting_window_end=time(20, 0),
        candidate_queue_enabled=True,
        candidate_queue_target_depth=2,
        candidate_preparation_window_start=time(9, 0),
        retry_until_post=True,
    )

    decision = scheduler.evaluate_cycle(
        config,
        _budget(tmp_path),
        posts_today=lambda destination, since: 0,
        queued_candidates=lambda destination: 0,
        now=datetime(2026, 7, 26, 10, 0, tzinfo=timezone.utc),
    )

    assert decision.should_run is True
    assert decision.reason == "ok"


def test_empty_candidate_queue_refills_after_daily_discovery_cadence(tmp_path) -> None:
    budget = _budget(tmp_path)
    reservation = budget.reserve(BudgetAmounts(scraper_runs=1))
    budget.commit(reservation.reservation_id)
    config = _config(
        tmp_path,
        runs_per_day=1,
        candidate_queue_enabled=True,
        candidate_queue_target_depth=2,
    )

    decision = scheduler.evaluate_cycle(
        config,
        budget,
        posts_today=lambda destination, since: 0,
        queued_candidates=lambda destination: 0,
        now=NOW,
    )

    assert decision.should_run is True
    assert decision.reason == "ok"


def test_candidate_queue_stops_when_primary_and_backup_are_ready(tmp_path) -> None:
    config = _config(
        tmp_path,
        candidate_queue_enabled=True,
        candidate_queue_target_depth=2,
        retry_until_post=True,
    )

    decision = scheduler.evaluate_cycle(
        config,
        _budget(tmp_path),
        posts_today=lambda destination, since: 0,
        queued_candidates=lambda destination: 2,
        now=NOW,
    )

    assert decision.should_run is False
    assert decision.reason == "candidate_queue_ready"


def test_evaluate_cycle_skips_before_local_audience_window_without_cost(
    tmp_path,
) -> None:
    budget = _budget(tmp_path)
    config = _config(
        tmp_path,
        posting_window_enabled=True,
        posting_timezone="Asia/Nicosia",
        posting_window_start=time(17, 0),
        posting_window_end=time(20, 0),
    )

    decision = scheduler.evaluate_cycle(
        config,
        budget,
        posts_today=lambda dest, since: 0,
        now=datetime(2026, 7, 12, 11, 0, tzinfo=timezone.utc),
    )

    assert decision.should_run is False
    assert decision.reason == "posting_window_closed"
    assert decision.alert is False
    assert budget.usage(datetime(2026, 7, 12).date()).allocated == BudgetAmounts()


def test_a_saturated_machine_defers_before_spending_the_expensive_part(
    tmp_path,
) -> None:
    """Three renders died 20 minutes in on 2026-08-17 with the box saturated.

    The pre-gate is where that is cheap to notice: no scraper, no LLM, no
    renderer, and no budget allocated.
    """

    from services.resource_preflight import MachineResources

    budget = _budget(tmp_path)

    decision = scheduler.evaluate_cycle(
        # The one test that is about the gate turns it back on, and injects the
        # reading so it still does not depend on the host.
        _config(tmp_path, resource_preflight_enabled=True),
        budget,
        posts_today=lambda dest, since: 0,
        now=NOW,
        resources=lambda: MachineResources(free_disk_gb=0.9, load_per_core=0.4),
    )

    assert decision.should_run is False
    assert decision.reason == "machine_saturated"
    assert "disk" in decision.message
    assert decision.exit_code == 0
    # Skipping is not an incident; the operator is not paged for a busy laptop.
    assert decision.alert is False
    assert budget.usage(NOW.date()).allocated == BudgetAmounts()


def test_a_healthy_machine_is_allowed_to_run(tmp_path) -> None:
    from services.resource_preflight import MachineResources

    decision = scheduler.evaluate_cycle(
        _config(tmp_path, resource_preflight_enabled=True),
        _budget(tmp_path),
        posts_today=lambda dest, since: 0,
        now=NOW,
        resources=lambda: MachineResources(free_disk_gb=80.0, load_per_core=0.6),
    )

    assert decision.should_run is True


def test_an_unmeasurable_machine_still_runs(tmp_path) -> None:
    """A failed probe must not be able to stop the pipeline indefinitely."""

    decision = scheduler.evaluate_cycle(
        _config(tmp_path, resource_preflight_enabled=True),
        _budget(tmp_path),
        posts_today=lambda dest, since: 0,
        now=NOW,
        resources=lambda: None,
    )

    assert decision.should_run is True


def test_a_machine_on_battery_defers_before_spending_the_expensive_part(
    tmp_path,
) -> None:
    """Every render attempted on battery on 2026-09-01/02 timed out throttled,
    each one discarding a discovered candidate; the pre-gate is where an
    unplugged box costs nothing.
    """

    from services.resource_preflight import MachineResources

    budget = _budget(tmp_path)

    decision = scheduler.evaluate_cycle(
        _config(
            tmp_path, resource_preflight_enabled=True, pause_on_battery=True
        ),
        budget,
        posts_today=lambda dest, since: 0,
        now=NOW,
        resources=lambda: MachineResources(
            free_disk_gb=80.0, load_per_core=0.6, on_battery=True
        ),
    )

    assert decision.should_run is False
    assert decision.reason == "machine_saturated"
    # The operator reads the cause from the message; it must name battery.
    assert "battery" in decision.message
    assert decision.exit_code == 0
    assert decision.alert is False
    assert budget.usage(NOW.date()).allocated == BudgetAmounts()


def test_a_machine_on_ac_power_is_allowed_to_run(tmp_path) -> None:
    from services.resource_preflight import MachineResources

    decision = scheduler.evaluate_cycle(
        _config(
            tmp_path, resource_preflight_enabled=True, pause_on_battery=True
        ),
        _budget(tmp_path),
        posts_today=lambda dest, since: 0,
        now=NOW,
        resources=lambda: MachineResources(
            free_disk_gb=80.0, load_per_core=0.6, on_battery=False
        ),
    )

    assert decision.should_run is True


def test_an_unknown_battery_state_still_runs(tmp_path) -> None:
    """A missing or failing pmset must fail open, exactly like a failed probe."""

    from services.resource_preflight import MachineResources

    decision = scheduler.evaluate_cycle(
        _config(
            tmp_path, resource_preflight_enabled=True, pause_on_battery=True
        ),
        _budget(tmp_path),
        posts_today=lambda dest, since: 0,
        now=NOW,
        resources=lambda: MachineResources(
            free_disk_gb=80.0, load_per_core=0.6, on_battery=None
        ),
    )

    assert decision.should_run is True


def test_the_battery_pause_can_be_disabled_for_deliberate_unplugged_runs(
    tmp_path,
) -> None:
    from services.resource_preflight import MachineResources

    decision = scheduler.evaluate_cycle(
        _config(
            tmp_path, resource_preflight_enabled=True, pause_on_battery=False
        ),
        _budget(tmp_path),
        posts_today=lambda dest, since: 0,
        now=NOW,
        resources=lambda: MachineResources(
            free_disk_gb=80.0, load_per_core=0.6, on_battery=True
        ),
    )

    assert decision.should_run is True


def test_the_battery_pause_ships_enabled_in_settings() -> None:
    """main() forwards the Settings value; unplugged production must pause."""

    assert Settings(mock_mode=True, _env_file=None).scheduler_pause_on_battery is True


def test_audience_window_uses_timezone_dst_rules(tmp_path) -> None:
    config = _config(
        tmp_path,
        posting_window_enabled=True,
        posting_timezone="Asia/Nicosia",
        posting_window_start=time(17, 0),
        posting_window_end=time(20, 0),
    )

    winter = scheduler.evaluate_cycle(
        config,
        _budget(tmp_path),
        posts_today=lambda dest, since: 0,
        now=datetime(2026, 1, 12, 16, 0, tzinfo=timezone.utc),
    )

    assert winter.should_run is True


def test_time_window_supports_overnight_ranges() -> None:
    assert scheduler._time_is_within_window(
        time(23, 30), start=time(22), end=time(2)
    )
    assert scheduler._time_is_within_window(
        time(1, 30), start=time(22), end=time(2)
    )
    assert not scheduler._time_is_within_window(
        time(12), start=time(22), end=time(2)
    )


def test_evaluate_cycle_skips_when_destination_post_capped(tmp_path) -> None:
    budget = _budget(tmp_path)
    captured: dict[str, object] = {}

    def posts_today(destination: Platform, since: datetime) -> int:
        captured["destination"] = destination
        captured["since"] = since
        return 2

    config = _config(tmp_path, max_posts_per_destination=2)
    decision = scheduler.evaluate_cycle(
        config, budget, posts_today=posts_today, now=NOW
    )

    assert decision.should_run is False
    assert decision.reason == "frequency_capped"
    assert decision.alert is False
    assert captured["destination"] == Platform.TIKTOK
    assert captured["since"] == datetime(
        NOW.year, NOW.month, NOW.day, tzinfo=timezone.utc
    )


def test_evaluate_cycle_blocks_on_budget_ceiling(tmp_path) -> None:
    budget = _budget(tmp_path, scraper_usd="0.04")
    config = _config(tmp_path, reservation=BudgetAmounts(scraper_usd="0.05"))

    decision = scheduler.evaluate_cycle(
        config,
        budget,
        posts_today=lambda dest, since: 0,
        now=NOW,
    )

    assert decision.should_run is False
    assert decision.reason == "budget_exhausted"
    assert decision.alert is True
    assert decision.exit_code == scheduler.EXIT_BUDGET_EXHAUSTED
    # check() must be non-mutating.
    assert budget.usage(NOW.date()).allocated == BudgetAmounts()


def test_twice_daily_cadence_allows_only_one_run_per_utc_slot(tmp_path) -> None:
    current = [datetime(2026, 7, 12, 1, 0, tzinfo=timezone.utc)]
    budget = RunBudget(
        tmp_path / "slots.sqlite",
        DailyCeilings(scraper_usd="1", scraper_runs=4, renders=4),
        clock=lambda: current[0],
    )
    config = _config(
        tmp_path,
        runs_per_day=2,
        reservation=BudgetAmounts(scraper_usd="0.05", scraper_runs=1, renders=1),
    )
    budget.commit(budget.reserve(config.reservation).reservation_id)

    same_slot = scheduler.evaluate_cycle(
        config,
        budget,
        posts_today=lambda dest, since: 0,
        now=datetime(2026, 7, 12, 2, 0, tzinfo=timezone.utc),
    )
    next_slot = scheduler.evaluate_cycle(
        config,
        budget,
        posts_today=lambda dest, since: 0,
        now=datetime(2026, 7, 12, 13, 0, tzinfo=timezone.utc),
    )

    assert same_slot.reason == "cadence_met"
    assert same_slot.should_run is False
    assert next_slot.should_run is True


def test_twice_daily_late_start_does_not_backfill_adjacent_run(tmp_path) -> None:
    current = [datetime(2026, 7, 12, 15, 0, tzinfo=timezone.utc)]
    budget = RunBudget(
        tmp_path / "late-slot.sqlite",
        DailyCeilings(scraper_usd="1", scraper_runs=4, renders=4),
        clock=lambda: current[0],
    )
    config = _config(tmp_path, runs_per_day=2)
    budget.commit(budget.reserve(config.reservation).reservation_id)

    decision = scheduler.evaluate_cycle(
        config,
        budget,
        posts_today=lambda dest, since: 0,
        now=datetime(2026, 7, 12, 16, 0, tzinfo=timezone.utc),
    )

    assert decision.should_run is False
    assert "current UTC cadence slot" in decision.message


# --------------------------------------------------------------------------- #
# run_scheduled_cycle (gate + run/skip + notify)
# --------------------------------------------------------------------------- #


def test_run_scheduled_cycle_authorized_success(tmp_path) -> None:
    budget = _budget(tmp_path)
    alerts, notify = _recorder()

    return_code = scheduler.run_scheduled_cycle(
        _config(tmp_path),
        budget,
        notify=notify,
        posts_today=lambda dest, since: 0,
        now=NOW,
        run=lambda cfg, bud: 0,
    )

    assert return_code == 0
    assert alerts == []


def test_run_scheduled_cycle_reports_no_suitable_video(tmp_path) -> None:
    budget = _budget(tmp_path)
    alerts, notify = _recorder()

    return_code = scheduler.run_scheduled_cycle(
        _config(tmp_path),
        budget,
        notify=notify,
        posts_today=lambda dest, since: 0,
        now=NOW,
        run=lambda cfg, bud: scheduler.EXIT_PIPELINE_NO_SUITABLE_VIDEO,
    )

    assert return_code == scheduler.EXIT_PIPELINE_NO_SUITABLE_VIDEO
    assert len(alerts) == 1
    assert alerts[0][0] == "no_suitable_video"


def test_run_scheduled_cycle_reports_error_and_timeout(tmp_path) -> None:
    alerts, notify = _recorder()

    for code in (scheduler.EXIT_PIPELINE_ERROR, scheduler.EXIT_TIMEOUT):
        return_code = scheduler.run_scheduled_cycle(
            _config(tmp_path),
            _budget(tmp_path),
            notify=notify,
            posts_today=lambda dest, since: 0,
            now=NOW,
            run=lambda cfg, bud, _code=code: _code,
        )
        assert return_code == code

    assert [kind for kind, _ in alerts] == ["error", "error"]


def test_child_budget_exit_code_is_preserved_and_classified(tmp_path) -> None:
    alerts, notify = _recorder()

    return_code = scheduler.run_scheduled_cycle(
        _config(tmp_path),
        _budget(tmp_path),
        notify=notify,
        posts_today=lambda dest, since: 0,
        now=NOW,
        run=lambda cfg, bud: scheduler.EXIT_BUDGET_EXHAUSTED,
    )

    assert return_code == scheduler.EXIT_BUDGET_EXHAUSTED
    assert alerts[0][0] == "budget_exhausted"


def test_run_scheduled_cycle_budget_skip_alerts_and_skips_run(tmp_path) -> None:
    budget = _budget(tmp_path, scraper_usd="0.04")
    alerts, notify = _recorder()

    return_code = scheduler.run_scheduled_cycle(
        _config(tmp_path, reservation=BudgetAmounts(scraper_usd="0.05")),
        budget,
        notify=notify,
        posts_today=lambda dest, since: 0,
        now=NOW,
        run=_fail_run,
    )

    assert return_code == scheduler.EXIT_BUDGET_EXHAUSTED
    assert len(alerts) == 1
    assert alerts[0][0] == "budget_exhausted"


def test_run_scheduled_cycle_dry_run_bypasses_gate(tmp_path) -> None:
    budget = _budget(tmp_path)
    alerts, notify = _recorder()
    calls: list[bool] = []

    def fake_run(cfg, bud) -> int:
        calls.append(True)
        return 0

    return_code = scheduler.run_scheduled_cycle(
        _config(tmp_path, dry_run=True),
        budget,
        notify=notify,
        posts_today=lambda dest, since: 999,
        now=NOW,
        run=fake_run,
    )

    assert return_code == 0
    assert calls == [True]
    assert alerts == []


def test_run_scheduled_cycle_dry_run_over_budget_returns_75(tmp_path) -> None:
    budget = _budget(tmp_path)
    alerts, notify = _recorder()

    def raising_run(cfg, bud) -> int:
        raise BudgetExceeded(
            NOW.date(), "scraper USD", Decimal("0.05"), Decimal("0.04")
        )

    return_code = scheduler.run_scheduled_cycle(
        _config(tmp_path, dry_run=True),
        budget,
        notify=notify,
        posts_today=lambda dest, since: 0,
        now=NOW,
        run=raising_run,
    )

    assert return_code == scheduler.EXIT_BUDGET_EXHAUSTED
    assert alerts == []  # dry-run must never page


def test_notification_failure_never_crashes(tmp_path) -> None:
    budget = _budget(tmp_path)

    def raising_notify(kind: str, message: str) -> None:
        raise RuntimeError("telegram down")

    # An error outcome triggers a notification; the raising hook must be swallowed.
    return_code = scheduler.run_scheduled_cycle(
        _config(tmp_path),
        budget,
        notify=raising_notify,
        posts_today=lambda dest, since: 0,
        now=NOW,
        run=lambda cfg, bud: scheduler.EXIT_PIPELINE_ERROR,
    )

    assert return_code == scheduler.EXIT_PIPELINE_ERROR


def test_main_installs_sigterm_handler_before_starting_any_child() -> None:
    class Stop(Exception):
        pass

    def stop(_pipeline_args):
        raise Stop

    previous_handler = signal.getsignal(signal.SIGTERM)
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(scheduler, "resolve_pipeline_invocation", stop)
            with pytest.raises(Stop):
                scheduler.main(["--once", "--", "--accounts", "example_creator_b"])
        # Without this handler launchd's SIGTERM kills the scheduler outright and
        # the pipeline child (its own session) keeps rendering as an orphan.
        assert signal.getsignal(signal.SIGTERM) is scheduler._raise_keyboard_interrupt
    finally:
        signal.signal(signal.SIGTERM, previous_handler)

    with pytest.raises(KeyboardInterrupt):
        scheduler._raise_keyboard_interrupt(signal.SIGTERM, None)


def test_preflight_configuration_failure_alerts_and_runs_nothing(
    tmp_path, monkeypatch
) -> None:
    alerts, notify = _recorder()
    settings = Settings(mock_mode=True, _env_file=None)

    def broken_registry(_invocation, _settings, **_kwargs):
        raise ValueError("source registry has no healthy or due TikTok profiles")

    def fake_get_settings():
        return settings

    fake_get_settings.cache_clear = lambda: None
    monkeypatch.setattr("config.get_settings", fake_get_settings)
    monkeypatch.setattr(scheduler, "_set_child_artifact_environment", lambda _dir: None)
    monkeypatch.setattr(scheduler, "default_notifier", lambda _settings: notify)
    monkeypatch.setattr(scheduler, "resolve_registry_invocation", broken_registry)
    # Keep the pytest process's own SIGTERM disposition untouched.
    monkeypatch.setattr(scheduler.signal, "signal", lambda *_args: None)

    return_code = scheduler.main(
        ["--once", "--", "--accounts", "example_creator_b", "--runs-dir", str(tmp_path)]
    )

    assert return_code == 2
    assert len(alerts) == 1
    assert alerts[0][0] == "error"
    assert "no healthy or due TikTok profiles" in alerts[0][1]


def test_child_path_expands_tilde_entries_like_media_subprocesses(
    tmp_path, monkeypatch
) -> None:
    tools = tmp_path / "bin"
    tools.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))

    environment = scheduler.sanitized_environment({"PATH": "~/bin"})

    assert environment["PATH"] == str(tools.resolve())


def test_pipeline_invocation_normalizes_targets_destination_and_runs_dir(
    tmp_path,
) -> None:
    invocation = scheduler.resolve_pipeline_invocation(
        [
            "--accounts",
            "@Example_Creator_I,example_creator_b",
            "@example_creator_j",
            "--runs-dir",
            str(tmp_path / "child-runs"),
        ]
    )

    assert invocation.discovery_targets == ("example_creator_b", "example_creator_d")
    assert invocation.source == Platform.YOUTUBE_SHORTS
    assert invocation.destination == Platform.TIKTOK
    assert invocation.runs_dir == (tmp_path / "child-runs").resolve()
    assert invocation.budget_db_path == invocation.runs_dir / "run_budget.sqlite"


def test_scheduler_rejects_child_path_and_destination_contradictions(
    tmp_path,
) -> None:
    args = scheduler.parse_args(
        [
            "--budget-db",
            str(tmp_path / "other.sqlite"),
            "--post-destination",
            Platform.TIKTOK.value,
            "--",
            "--route",
            "tiktok_to_youtube",
            "--queries",
            "tennis rally",
            "--runs-dir",
            str(tmp_path / "child-runs"),
        ]
    )
    invocation = scheduler.resolve_pipeline_invocation(args.pipeline_args)

    with pytest.raises(ValueError, match="--budget-db contradicts"):
        scheduler._validate_derived_configuration(
            args,
            invocation=invocation,
            ceilings=DailyCeilings(
                scraper_usd="1", scraper_runs=20, renders=10, publish_attempts=10
            ),
            reservation=BudgetAmounts(
                scraper_usd="0.05", scraper_runs=1, renders=1
            ),
        )

    args.budget_db = invocation.budget_db_path
    with pytest.raises(ValueError, match="--post-destination contradicts"):
        scheduler._validate_derived_configuration(
            args,
            invocation=invocation,
            ceilings=DailyCeilings(
                scraper_usd="1", scraper_runs=20, renders=10, publish_attempts=10
            ),
            reservation=BudgetAmounts(
                scraper_usd="0.05", scraper_runs=1, renders=1
            ),
        )


def test_pipeline_rejects_conflicting_destination_aliases() -> None:
    from run_pipeline import _resolve_platforms, parse_args

    args = parse_args(
        [
            "--accounts",
            "example_creator_b",
            "--destination-platform",
            Platform.TIKTOK.value,
            "--platform",
            Platform.YOUTUBE_SHORTS.value,
        ]
    )

    with pytest.raises(ValueError, match="must not disagree"):
        _resolve_platforms(args)


# --------------------------------------------------------------------------- #
# run_pipeline._terminal_exit_code (child outcome classification)
# --------------------------------------------------------------------------- #


def test_terminal_exit_code_classifies_child_outcome() -> None:
    from graph import SCOUT_NO_CANDIDATES_LOG
    from run_pipeline import _terminal_exit_code

    assert _terminal_exit_code(True, {"current_stage": PipelineStage.FAILED.value}) == 0
    assert (
        _terminal_exit_code(
            False,
            {
                "current_stage": PipelineStage.FAILED.value,
                "logs": ["noise", SCOUT_NO_CANDIDATES_LOG],
            },
        )
        == scheduler.EXIT_PIPELINE_NO_SUITABLE_VIDEO
    )
    assert (
        _terminal_exit_code(
            False,
            {"current_stage": PipelineStage.FAILED.value, "logs": ["boom"]},
        )
        == scheduler.EXIT_PIPELINE_ERROR
    )
    assert (
        _terminal_exit_code(
            False, {"current_stage": PipelineStage.PUBLISHED.value}
        )
        == 0
    )


def test_a_cycle_where_every_candidate_was_filtered_is_not_an_error() -> None:
    """Observed 2026-08-17 13:38: candidates found, all filtered, exit 21.

    The scout only logs its exhaustion line when discovery itself returned
    nothing. When candidates arrive and every gate rejects them, the run used to
    fall through to EXIT_PIPELINE_ERROR, so an ordinary empty cycle paged the
    operator as a failure - on a candidate-starved pipeline, most cycles.
    """

    from run_pipeline import _terminal_exit_code

    assert (
        _terminal_exit_code(
            False,
            {
                "current_stage": PipelineStage.FAILED.value,
                "logs": ["Filtered 4 candidates below 50,000 views"],
                "active_brief": None,
            },
        )
        == scheduler.EXIT_PIPELINE_NO_SUITABLE_VIDEO
    )


def test_a_failure_after_a_brief_was_built_is_still_an_error() -> None:
    """Filtering earlier in the same run must not excuse a later fault.

    A run that selected a source, briefed it, and then broke in the renderer or
    publisher is exactly what exit 21 is for; those logs also carry discovery
    reasons from the candidates that lost.
    """

    from run_pipeline import _terminal_exit_code

    assert (
        _terminal_exit_code(
            False,
            {
                "current_stage": PipelineStage.FAILED.value,
                "logs": ["Filtered 4 candidates below 50,000 views", "render failed"],
                "active_brief": {"hook_text": "a brief that existed"},
            },
        )
        == scheduler.EXIT_PIPELINE_ERROR
    )


def test_an_unexplained_failure_still_pages() -> None:
    """No brief and no reason codes is not a quiet outcome; it is unexplained."""

    from run_pipeline import _terminal_exit_code

    assert (
        _terminal_exit_code(
            False,
            {
                "current_stage": PipelineStage.FAILED.value,
                "logs": ["boom"],
                "active_brief": None,
            },
        )
        == scheduler.EXIT_PIPELINE_ERROR
    )


def test_child_environment_addresses_every_run_scoped_store(
    tmp_path, monkeypatch
) -> None:
    from config import Settings as _Settings

    runs_dir = tmp_path / "child-runs"
    monkeypatch.setattr(scheduler.os, "environ", {})

    scheduler._set_child_artifact_environment(runs_dir)

    environment = scheduler.os.environ
    settings = _Settings(mock_mode=True, _env_file=None, **{
        key.lower(): value for key, value in environment.items()
    })
    # Parent and child must resolve the same file for every run-scoped store.
    assert settings.candidate_queue_path == runs_dir / "candidate_queue.sqlite"
    assert settings.source_registry_path == runs_dir / "source_registry.sqlite"
    assert (
        settings.telegram_review_registry_path
        == runs_dir / "telegram_reviews.sqlite"
    )
    assert (
        settings.telegram_notification_state_path
        == runs_dir / "telegram_notifications.sqlite"
    )
    assert settings.publish_ledger_path == runs_dir / "publish_ledger.sqlite"
    assert set(environment) <= scheduler._application_environment_keys()


def test_scheduler_reserves_for_the_backup_discovery_pass(tmp_path) -> None:
    """The scheduler gate must see the same worst case the child reserves.

    run_pipeline reserves two discovery passes when a backup tier exists. If the
    scheduler resolves only the primary tier, its daily ceiling is computed
    against a smaller worst case than the cycle can actually spend.
    """

    settings = Settings(
        mock_mode=True,
        mock_scraper=False,
        scraper_provider="apify",
        tiktok_discovery_provider="configured",
        scraper_api_key="apify-secret",
        apify_max_total_charge_usd=0.5,
        _env_file=None,
    )
    route = [
        "--source-platform",
        "tiktok",
        "--destination-platform",
        "youtube_shorts",
    ]

    with_backups = scheduler.resolve_pipeline_invocation(
        ["--accounts", "example_creator_b", "--backup-accounts", "example_creator_d", *route]
    )
    without_backups = scheduler.resolve_pipeline_invocation(
        ["--accounts", "example_creator_b", *route]
    )

    assert with_backups.backup_targets == ("example_creator_d",)
    assert without_backups.backup_targets == ()

    _, reserved_with = scheduler._derive_budget_configuration(
        settings,
        with_backups.discovery_targets,
        source_platform=with_backups.source,
        backup_targets=with_backups.backup_targets,
    )
    _, reserved_without = scheduler._derive_budget_configuration(
        settings,
        without_backups.discovery_targets,
        source_platform=without_backups.source,
        backup_targets=without_backups.backup_targets,
    )

    assert reserved_without.scraper_runs == 1
    assert reserved_with.scraper_runs == 2
    assert reserved_with.scraper_usd == reserved_without.scraper_usd * 2


def _tiered_registry(tmp_path, registered: list[str]):
    """Build a registry holding every account, as a long-running one would."""

    from models import Platform
    from services.source_registry import SourceRegistry

    root = tmp_path.resolve()
    settings = Settings(
        mock_mode=True,
        source_registry_enabled=True,
        tiktok_discovery_provider="yt_dlp",
        source_registry_path=root / "reg.sqlite",
        _env_file=None,
    )
    registry = SourceRegistry(settings, runs_dir=root)
    registry.register_many(
        registered,
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
    )
    return settings, root, registry


def _tiered_invocation(root, primaries: list[str], backups: list[str]):
    argv = ["--accounts", *primaries]
    if backups:
        argv += ["--backup-accounts", *backups]
    argv += [
        "--source-platform",
        "tiktok",
        "--destination-platform",
        "youtube_shorts",
        "--runs-dir",
        str(root),
    ]
    return scheduler.resolve_pipeline_invocation(argv)


def test_registry_rewrite_keeps_the_configured_source_tiers(tmp_path) -> None:
    """The registry must not write healthy backups into the primary tier.

    active_accounts returns every healthy account. Writing that whole list into
    --accounts re-introduces a configured backup as a primary, which trips the
    "a backup cannot repeat a primary" rule and fails the entire cycle.
    """

    settings, root, _ = _tiered_registry(
        tmp_path,
        ["example_creator_a", "example_creator_c", "example_creator_e", "example_creator_l", "example_creator_m"],
    )
    invocation = _tiered_invocation(
        root, ["example_creator_a", "example_creator_c"], ["example_creator_e"]
    )

    resolved = scheduler.resolve_registry_invocation(invocation, settings)

    assert resolved.discovery_targets == ("example_creator_a", "example_creator_c")
    # Newly registered accounts join the backup tier rather than displacing the
    # operator's chosen primaries.
    assert set(resolved.backup_targets) == {"example_creator_e", "example_creator_l", "example_creator_m"}


def test_registry_rewrite_is_unchanged_without_a_backup_tier(tmp_path) -> None:
    settings, root, _ = _tiered_registry(
        tmp_path, ["example_creator_a", "example_creator_c", "example_creator_e"]
    )
    invocation = _tiered_invocation(
        root, ["example_creator_a", "example_creator_c", "example_creator_e"], []
    )

    resolved = scheduler.resolve_registry_invocation(invocation, settings)

    assert set(resolved.discovery_targets) == {
        "example_creator_a",
        "example_creator_c",
        "example_creator_e",
    }
    assert resolved.backup_targets == ()


def test_quarantined_primaries_promote_the_healthy_backups(tmp_path) -> None:
    """Tiering is a preference, not a reason for the route to go dark."""

    from models import Platform

    settings, root, registry = _tiered_registry(
        tmp_path, ["example_creator_a", "example_creator_c", "example_creator_e"]
    )
    # Quarantine both primaries the way a real probe would: registering an
    # account leaves it due, so only a recorded failure takes it out of rotation.
    for account in ("example_creator_a", "example_creator_c"):
        registry.record_failure(
            account,
            source_platform=Platform.TIKTOK,
            destination_platform=Platform.YOUTUBE_SHORTS,
            error_type="profile_empty",
        )
    invocation = _tiered_invocation(
        root, ["example_creator_a", "example_creator_c"], ["example_creator_e"]
    )

    resolved = scheduler.resolve_registry_invocation(invocation, settings)

    assert resolved.discovery_targets == ("example_creator_e",)
    assert resolved.backup_targets == ()


def test_empty_discovery_alert_carries_the_runs_own_reasons(tmp_path) -> None:
    """The alert has to say WHY, or an empty search hides a real fault.

    The child is a separate process, so this side sees only an exit code and
    every empty run produced one identical sentence. A config value that
    rejected every candidate therefore stayed invisible for eleven days while
    the run's own log said "local analysis failed (ValueError)".
    """

    assert scheduler._discovery_reason_detail(tmp_path) == ""

    (tmp_path / scheduler.DISCOVERY_REASONS_FILENAME).write_text(
        json.dumps(
            {
                "exit_code": scheduler.EXIT_PIPELINE_NO_SUITABLE_VIDEO,
                "reasons": ["Rejected source 748353: local analysis failed."],
            }
        ),
        encoding="utf-8",
    )

    detail = scheduler._discovery_reason_detail(tmp_path)

    assert "local analysis failed" in detail
    assert "What the run actually reported" in detail


def test_discovery_reason_detail_survives_a_corrupt_file(tmp_path) -> None:
    """Diagnostics must never break the alert they are decorating."""

    (tmp_path / scheduler.DISCOVERY_REASONS_FILENAME).write_text(
        "not json", encoding="utf-8"
    )

    assert scheduler._discovery_reason_detail(tmp_path) == ""


def test_failure_detail_is_never_borrowed_from_another_supervisor(tmp_path) -> None:
    (tmp_path / scheduler.DISCOVERY_REASONS_FILENAME).write_text(
        json.dumps(
            {
                "exit_code": scheduler.EXIT_PIPELINE_ERROR,
                "thread_id": "other-thread",
                "category": "render",
                "summary": "other run failed",
                "reasons": ["other run failed"],
            }
        ),
        encoding="utf-8",
    )

    detail = scheduler._discovery_reason_detail(
        tmp_path,
        expected_exit_code=scheduler.EXIT_PIPELINE_ERROR,
        expected_thread_id="this-thread",
    )

    assert detail == ""


@pytest.mark.parametrize(
    ("category", "expected_kind", "expected_text"),
    [
        ("render", "render_failed", "Remotion render timed out"),
        ("watermark_removal", "watermark_failed", "could not repair"),
        ("preflight", "preflight_failed", "Ollama model is not installed"),
    ],
)
def test_failed_child_alert_names_its_stage(
    tmp_path,
    category: str,
    expected_kind: str,
    expected_text: str,
) -> None:
    summary = {
        "render": "Remotion render timed out",
        "watermark_removal": "clean-plate could not repair the watermark",
        "preflight": "required Ollama model is not installed",
    }[category]
    (tmp_path / scheduler.DISCOVERY_REASONS_FILENAME).write_text(
        json.dumps(
            {
                "exit_code": scheduler.EXIT_PIPELINE_ERROR,
                "thread_id": "expected-thread",
                "category": category,
                "summary": summary,
                "reasons": [summary],
            }
        ),
        encoding="utf-8",
    )
    alerts: list[tuple[str, str]] = []

    scheduler._notify_child_outcome(
        lambda kind, message: alerts.append((kind, message)),
        scheduler.EXIT_PIPELINE_ERROR,
        runs_dir=tmp_path,
        expected_thread_id="expected-thread",
    )

    assert alerts[0][0] == expected_kind
    assert expected_text in alerts[0][1]


def test_pipeline_option_value_accepts_split_and_equals_forms() -> None:
    assert (
        scheduler._pipeline_option_value(
            ("--route", "tiktok_to_youtube", "--thread-id", "split"),
            "--thread-id",
        )
        == "split"
    )
    assert (
        scheduler._pipeline_option_value(("--thread-id=joined",), "--thread-id")
        == "joined"
    )


def test_the_scheduler_no_longer_defaults_to_dead_source_handles() -> None:
    """A default account list silently aims discovery at nothing.

    The previous default named two handles that had stopped existing, which
    reads as "no videos found" on every cycle rather than as a misconfiguration.
    """

    assert scheduler.DEFAULT_PIPELINE_ARGS == ()
