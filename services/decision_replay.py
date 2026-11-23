"""Sanitized, side-effect-free replay of supply and portfolio decisions."""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from typing import Literal

from pydantic import Field

from config import Settings
from models import StrictSchema
from services.content_portfolio import build_portfolio_plan
from services.source_supply import build_source_supply_forecast


LiteralVersion = Literal[1]


class ReplayInputs(StrictSchema):
    captured_at: datetime
    ready_items: int = Field(ge=0)
    healthy_sources: int = Field(ge=0)
    blocker: str | None = Field(
        default=None,
        max_length=100,
        pattern=r"^[a-z0-9_]+$",
    )
    discovery_total_runs: int = Field(ge=0)
    discovery_successful_runs: int = Field(ge=0)
    original_published_this_week: bool


class DecisionSnapshot(StrictSchema):
    schema_version: LiteralVersion = 1
    inputs: ReplayInputs
    decisions: dict[str, object]
def build_decisions(inputs: ReplayInputs, settings: Settings) -> dict[str, object]:
    forecast = build_source_supply_forecast(
        settings,
        ready_items=inputs.ready_items,
        healthy_sources=inputs.healthy_sources,
        blocker=inputs.blocker,
        now=inputs.captured_at,
        discovery_total_runs=inputs.discovery_total_runs,
        discovery_successful_runs=inputs.discovery_successful_runs,
    )
    portfolio = build_portfolio_plan(
        forecast,
        today=date.fromisoformat(inputs.captured_at.date().isoformat()),
        original_published_this_week=inputs.original_published_this_week,
    )
    return {"source_supply": forecast.as_dict(), "portfolio": portfolio.as_dict()}


def capture_snapshot(path: Path, inputs: ReplayInputs, settings: Settings) -> DecisionSnapshot:
    snapshot = DecisionSnapshot(inputs=inputs, decisions=build_decisions(inputs, settings))
    if path.exists():
        raise FileExistsError("decision snapshot already exists")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(snapshot.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return snapshot


def replay_snapshot(path: Path, settings: Settings) -> dict[str, object]:
    snapshot = DecisionSnapshot.model_validate_json(path.read_text(encoding="utf-8"))
    current = build_decisions(snapshot.inputs, settings)
    return {
        "matches": current == snapshot.decisions,
        "recorded": snapshot.decisions,
        "current": current,
        "side_effects": "disabled",
    }


__all__ = ["DecisionSnapshot", "ReplayInputs", "capture_snapshot", "replay_snapshot"]
