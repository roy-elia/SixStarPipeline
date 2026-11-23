from __future__ import annotations

from datetime import datetime, timezone

from config import Settings
from services.source_supply import build_source_supply_forecast


def test_source_supply_reports_runway_and_event_aware_retry() -> None:
    settings = Settings(
        scheduler_youtube_daily_post_goal_enabled=True,
        weekly_digest_youtube_daily_target=1,
        scheduler_runs_per_day=1,
        candidate_queue_target_depth=2,
        _env_file=None,
        supervisor_no_candidate_max_backoff_seconds=7200,
    )

    quiet = build_source_supply_forecast(
        settings,
        ready_items=0,
        healthy_sources=1,
        blocker="discovery_already_used",
        now=datetime(2026, 9, 25, tzinfo=timezone.utc),
    )
    active = build_source_supply_forecast(
        settings,
        ready_items=2,
        healthy_sources=1,
        blocker=None,
        now=datetime(2026, 10, 8, tzinfo=timezone.utc),
    )

    assert quiet.drought_active is True
    assert quiet.runway_days == 0
    assert quiet.recommended_retry_seconds == 7200
    assert quiet.healthy_source_shortfall == 2
    assert quiet.recovery_action == "wait_for_fresh_source"
    assert active.runway_days == 2
    assert active.tournament_activity == "Shanghai Masters:active"
    assert active.recommended_retry_seconds == 900


def test_source_supply_uses_schedule_and_measured_funnel_when_retry_goal_is_off() -> None:
    settings = Settings(
        scheduler_youtube_daily_post_goal_enabled=False,
        weekly_digest_youtube_daily_target=1,
        scheduler_runs_per_day=1,
        candidate_queue_target_depth=2,
        _env_file=None,
    )

    forecast = build_source_supply_forecast(
        settings,
        ready_items=2,
        healthy_sources=1,
        blocker=None,
        now=datetime(2026, 9, 25, tzinfo=timezone.utc),
        discovery_total_runs=20,
        discovery_successful_runs=5,
    )

    assert forecast.weekly_goal == 7
    assert forecast.runway_days == 2
    assert forecast.historical_yield == 0.25
    assert forecast.estimated_discovery_runs_per_item == 4
    assert forecast.expected_weekly_candidates == 1.75
    assert forecast.weekly_supply_gap == -5.25
    assert forecast.probability_at_least_one_candidate_next_week == 0.8665
    assert forecast.runway_confidence == "measured"
    assert forecast.estimated_discovery_runs_to_target == 0
