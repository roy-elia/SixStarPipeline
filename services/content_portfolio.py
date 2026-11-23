"""Plan licensed edits and operator-recorded analysis as separate content lanes."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date
from typing import Literal

from services.source_supply import SourceSupplyForecast


Lane = Literal["licensed_edit", "original_analysis"]


@dataclass(frozen=True, slots=True)
class PortfolioPlan:
    week_start: date
    licensed_edit_slots: int
    original_analysis_slots: int
    next_lane: Lane
    reason: str
    requires_operator_recording: bool

    def as_dict(self) -> dict[str, object]:
        payload = asdict(self)
        payload["week_start"] = self.week_start.isoformat()
        return payload


def build_portfolio_plan(
    forecast: SourceSupplyForecast,
    *,
    today: date,
    original_published_this_week: bool,
    reserve_original_per_week: int = 1,
) -> PortfolioPlan:
    """Reserve analysis capacity and switch lanes before licensed supply reaches zero."""

    if reserve_original_per_week < 0:
        raise ValueError("reserved original-analysis slots cannot be negative")
    week_start = today.fromordinal(today.toordinal() - today.weekday())
    total_slots = max(forecast.weekly_goal, reserve_original_per_week)
    original_slots = min(reserve_original_per_week, total_slots)
    licensed_slots = max(0, total_slots - original_slots)
    original_due = original_slots > 0 and not original_published_this_week
    low_runway = forecast.runway_days is not None and forecast.runway_days < 3
    if original_due and low_runway:
        next_lane: Lane = "original_analysis"
        reason = "weekly_original_due_and_licensed_runway_low"
    elif original_due:
        next_lane = "original_analysis"
        reason = "weekly_original_due"
    elif forecast.drought_active or low_runway:
        next_lane = "original_analysis"
        reason = "licensed_runway_low"
    else:
        next_lane = "licensed_edit"
        reason = "licensed_inventory_available"
    return PortfolioPlan(
        week_start=week_start,
        licensed_edit_slots=licensed_slots,
        original_analysis_slots=original_slots,
        next_lane=next_lane,
        reason=reason,
        # Original analysis is deliberately blocked on a human voice recording.
        requires_operator_recording=next_lane == "original_analysis",
    )


__all__ = ["PortfolioPlan", "build_portfolio_plan"]
