from services.resilience_drill import run_resilience_drill


def test_fault_injection_drill_isolated_and_passes() -> None:
    result = run_resilience_drill()

    assert result["passed"] is True
    assert result["external_side_effects"] is False
    assert set(result["scenarios"]) == {
        "expired_oauth",
        "telegram_outage",
        "full_disk",
        "killed_render",
        "corrupt_backup",
        "stale_rights",
        "interrupted_sqlite",
    }
