import os
from pathlib import Path

import pytest

from simulate_pipeline import (
    _approval_interrupt_payload,
    _force_isolated_mock_environment,
)


def test_simulation_disables_the_moving_source_age_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SOURCE_MIN_AGE_DAYS", raising=False)

    _force_isolated_mock_environment(tmp_path, local_llm=False)

    assert os.environ["SOURCE_MIN_AGE_DAYS"] == "0"


def test_simulation_overrides_production_environment_and_notification_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENVIRONMENT", "production")

    _force_isolated_mock_environment(tmp_path, local_llm=False)

    assert os.environ["ENVIRONMENT"] == "development"
    assert os.environ["TELEGRAM_NOTIFICATION_STATE_PATH"] == str(
        tmp_path / "telegram-notifications.sqlite"
    )


def test_simulation_reports_an_early_terminal_state() -> None:
    with pytest.raises(
        RuntimeError,
        match="stopped before approval at failed: Scout found no source videos",
    ):
        _approval_interrupt_payload(
            {
                "current_stage": "failed",
                "logs": ["Scout found no source videos"],
            }
        )
