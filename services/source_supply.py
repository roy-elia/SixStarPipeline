"""Source runway and drought projections for operations and scheduling."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from config import Settings
from services.audit import AuditService
from services.discovery_diagnostics import classify_discovery_failure_logs
from services.tennis_calendar import resolve_tournament_context


@dataclass(frozen=True, slots=True)
class SourceSupplyForecast:
    ready_items: int
    daily_goal: float
    weekly_goal: int
    runway_days: float | None
    historical_yield: float | None
    yield_sample_runs: int
    estimated_discovery_runs_per_item: float | None
    expected_weekly_candidates: float | None
    weekly_supply_gap: float | None
    probability_at_least_one_candidate_next_week: float | None
    runway_confidence: str
    target_depth: int
    shortfall: int
    healthy_source_target: int
    healthy_source_shortfall: int
    estimated_discovery_runs_to_target: float | None
    drought_active: bool
    drought_reason: str | None
    recovery_action: str
    tournament_activity: str | None
    recommended_retry_seconds: int

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


def latest_discovery_failure_reasons(
    settings: Settings,
    *,
    runs_dir: Path,
) -> list[str]:
    """Read the newest real failed run without treating test thread ``local`` as live."""

    root = AuditService(settings, runs_dir=runs_dir).runs_dir
    try:
        candidates = sorted(
            (
                path
                for path in root.iterdir()
                if path.is_dir() and not path.is_symlink() and path.name != "local"
            ),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
    except (FileNotFoundError, OSError):
        return []
    for run_dir in candidates:
        try:
            state = json.loads(
                (run_dir / "latest_state.json").read_text(encoding="utf-8")
            )
        except (FileNotFoundError, OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(state, dict) or state.get("current_stage") != "failed":
            continue
        logs = state.get("logs")
        return (
            list(classify_discovery_failure_logs(logs))
            if isinstance(logs, list)
            else []
        )
    return []


def latest_pipeline_failure_code(settings: Settings, *, runs_dir: Path) -> str | None:
    """Return the newest real run's stable failure code, when one was recorded."""

    root = AuditService(settings, runs_dir=runs_dir).runs_dir
    try:
        candidates = sorted(
            (
                path
                for path in root.iterdir()
                if path.is_dir() and not path.is_symlink() and path.name != "local"
            ),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
    except (FileNotFoundError, OSError):
        return None
    for run_dir in candidates:
        try:
            state = json.loads(
                (run_dir / "latest_state.json").read_text(encoding="utf-8")
            )
        except (FileNotFoundError, OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(state, dict) or state.get("current_stage") != "failed":
            continue
        output = state.get("render_output")
        if isinstance(output, dict):
            code = output.get("failure_code")
            if isinstance(code, str) and code:
                return code[:64]
        return None
    return None


def build_source_supply_forecast(
    settings: Settings,
    *,
    ready_items: int,
    healthy_sources: int,
    blocker: str | None,
    now: datetime,
    discovery_total_runs: int = 0,
    discovery_successful_runs: int = 0,
) -> SourceSupplyForecast:
    """Project usable inventory and a reason-aware discovery retry interval."""

    if now.tzinfo is None:
        raise ValueError("source supply timestamp must include a timezone")
    instant = now.astimezone(timezone.utc)
    if discovery_total_runs < 0 or discovery_successful_runs < 0:
        raise ValueError("discovery history counts cannot be negative")
    if discovery_successful_runs > discovery_total_runs:
        raise ValueError("successful discovery runs cannot exceed total runs")
    # The digest target is the operator's actual publication schedule. The
    # daily-goal flag controls retry behaviour inside a window; it must not make
    # capacity planning pretend that the publication schedule is disabled.
    scheduled_daily = settings.weekly_digest_youtube_daily_target
    if settings.max_daily_posts_per_destination > 0:
        scheduled_daily = min(
            scheduled_daily,
            settings.max_daily_posts_per_destination,
        )
    weekly_goal = scheduled_daily * 7
    daily_goal = weekly_goal / 7.0
    runway = round(ready_items / daily_goal, 2) if daily_goal > 0 else None
    historical_yield = (
        discovery_successful_runs / discovery_total_runs
        if discovery_total_runs
        else None
    )
    estimated_runs = (
        round(1.0 / historical_yield, 2)
        if historical_yield is not None and historical_yield > 0
        else None
    )
    weekly_discovery_runs = settings.scheduler_runs_per_day * 7
    expected_weekly_candidates = (
        round(historical_yield * weekly_discovery_runs, 2)
        if historical_yield is not None
        else None
    )
    weekly_supply_gap = (
        round(expected_weekly_candidates - weekly_goal, 2)
        if expected_weekly_candidates is not None
        else None
    )
    probability_at_least_one = (
        round(1 - (1 - historical_yield) ** weekly_discovery_runs, 4)
        if historical_yield is not None
        else None
    )
    confidence = (
        "measured"
        if discovery_total_runs >= 20
        else "early"
        if discovery_total_runs > 0
        else "unmeasured"
    )
    context = resolve_tournament_context(
        instant,
        enabled=settings.youtube_search_tournament_context_enabled,
        override=settings.youtube_search_tournament_override,
        override_year=settings.youtube_search_tournament_override_year,
        override_expires_at=settings.youtube_search_tournament_override_expires_at,
    )
    drought_active = ready_items == 0 and blocker is not None
    base_retry = 15 * 60
    recommended_retry = (
        base_retry
        if context is not None and context.phase in {"upcoming", "active"}
        else min(settings.supervisor_no_candidate_max_backoff_seconds, 2 * 60 * 60)
    )
    if healthy_sources == 0:
        recommended_retry = max(recommended_retry, 2 * 60 * 60)
    source_shortfall = max(
        0,
        settings.source_supply_healthy_source_target - healthy_sources,
    )
    recovery_action = _recovery_action(blocker, healthy_sources=healthy_sources)
    return SourceSupplyForecast(
        ready_items=ready_items,
        daily_goal=daily_goal,
        weekly_goal=weekly_goal,
        runway_days=runway,
        historical_yield=(
            round(historical_yield, 4) if historical_yield is not None else None
        ),
        yield_sample_runs=discovery_total_runs,
        estimated_discovery_runs_per_item=estimated_runs,
        expected_weekly_candidates=expected_weekly_candidates,
        weekly_supply_gap=weekly_supply_gap,
        probability_at_least_one_candidate_next_week=probability_at_least_one,
        runway_confidence=confidence,
        target_depth=settings.candidate_queue_target_depth,
        shortfall=max(0, settings.candidate_queue_target_depth - ready_items),
        healthy_source_target=settings.source_supply_healthy_source_target,
        healthy_source_shortfall=source_shortfall,
        estimated_discovery_runs_to_target=(
            round(
                max(0, settings.candidate_queue_target_depth - ready_items)
                * estimated_runs,
                2,
            )
            if estimated_runs is not None
            else None
        ),
        drought_active=drought_active,
        drought_reason=blocker if drought_active else None,
        recovery_action=recovery_action,
        tournament_activity=(
            f"{context.name}:{context.phase}" if context is not None else None
        ),
        recommended_retry_seconds=int(recommended_retry),
    )


def _recovery_action(blocker: str | None, *, healthy_sources: int) -> str:
    if blocker and "oauth" in blocker:
        return "restore_oauth"
    if blocker == "discovery_already_used":
        return "wait_for_fresh_source"
    if blocker and "technical_quality" in blocker:
        return "onboard_higher_quality_rights_cleared_source"
    if blocker and "previously_rejected" in blocker:
        return "expand_rights_cleared_source_pool"
    if blocker and ("dependency" in blocker or "renderer" in blocker):
        return "repair_renderer_runtime"
    if healthy_sources == 0:
        return "onboard_rights_cleared_source"
    if blocker:
        return "review_discovery_diagnostics"
    return "maintain_source_buffer"


def tournament_activity_is_high(settings: Settings, *, now: datetime) -> bool:
    context = resolve_tournament_context(
        now,
        enabled=settings.youtube_search_tournament_context_enabled,
        override=settings.youtube_search_tournament_override,
        override_year=settings.youtube_search_tournament_override_year,
        override_expires_at=settings.youtube_search_tournament_override_expires_at,
    )
    return context is not None and context.phase in {"upcoming", "active"}
