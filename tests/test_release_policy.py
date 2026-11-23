"""Render error budgets freeze only feature expansion."""

from services.release_policy import assess_render_change_policy


def test_missed_render_slo_blocks_feature_changes() -> None:
    verdict = assess_render_change_policy(
        {"status": "missed"},
        change_class="feature",
    )

    assert verdict["allowed"] is False
    assert verdict["render_slo_status"] == "missed"


def test_missed_render_slo_allows_reliability_recovery() -> None:
    verdict = assess_render_change_policy(
        {"status": "missed"},
        change_class="reliability",
    )

    assert verdict["allowed"] is True


def test_collecting_sample_does_not_claim_stability() -> None:
    verdict = assess_render_change_policy(
        {"status": "collecting"},
        change_class="feature",
    )

    assert verdict["allowed"] is True
    assert "do not declare" in str(verdict["reason"])
