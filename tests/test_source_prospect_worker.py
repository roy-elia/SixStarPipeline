"""Tests for unattended source prospect refresh and alerts."""

from __future__ import annotations

from pathlib import Path

import pytest

import source_prospect_worker
from config import Settings


@pytest.mark.asyncio
async def test_worker_sends_actionable_promotion_and_rights_alerts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(
        mock_mode=True,
        source_prospect_refresh_enabled=True,
        source_prospect_alerts_enabled=True,
        rights_ledger_path=tmp_path / "rights.sqlite",
        source_registry_path=tmp_path / "source.sqlite",
        _env_file=None,
    )
    alerts: list[str] = []

    async def discover(**kwargs: object) -> dict[str, object]:
        return {
            "configured": 2,
            "probed": 2,
            "skipped_fresh": 0,
            "retired_irrelevant": [],
            "relevant": ["licensed", "blocked"],
            "promoted": ["licensed"],
            "new_relevant_without_rights": ["blocked"],
            "rights_gate_bypassed": False,
        }

    async def alert(message: str, **kwargs: object) -> None:
        alerts.append(message)

    monkeypatch.setattr(source_prospect_worker, "get_settings", lambda: settings)
    monkeypatch.setattr(
        source_prospect_worker,
        "discover_source_prospects",
        discover,
    )
    monkeypatch.setattr(source_prospect_worker, "send_operational_alert", alert)

    result = await source_prospect_worker.main(
        ("--runs-dir", str(tmp_path / "runs"))
    )

    assert result == 0
    assert "Activated rights-cleared" in alerts[0]
    assert "@licensed" in alerts[0]
    assert "remain blocked" in alerts[1]
    assert "@blocked" in alerts[1]


@pytest.mark.asyncio
async def test_disabled_worker_performs_no_discovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(
        mock_mode=True,
        source_prospect_refresh_enabled=False,
        _env_file=None,
    )
    monkeypatch.setattr(source_prospect_worker, "get_settings", lambda: settings)

    result = await source_prospect_worker.main(
        ("--runs-dir", str(tmp_path / "runs"))
    )

    assert result == 0
