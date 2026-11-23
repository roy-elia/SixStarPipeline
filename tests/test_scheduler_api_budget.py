"""The Claude API ceiling inside the scheduler's budget gate."""

from __future__ import annotations

from decimal import Decimal

import scheduler
from services.api_spend import ApiSpendUnavailable
from test_scheduler_search_request import NOW, _budget, _config, _spend_the_daily_cadence


def _decide(config, budget, headroom, **kwargs):
    return scheduler.evaluate_cycle(
        config, budget, posts_today=lambda *_: 0, now=NOW, api_headroom=headroom, **kwargs
    )


def test_a_run_that_cannot_fit_its_worst_case_api_cost_does_not_start(tmp_path) -> None:
    config = _config(tmp_path, api_run_budget_usd=Decimal("1.50"))
    decision = _decide(config, _budget(tmp_path), lambda: Decimal("1.49"))
    assert decision.should_run is False
    assert decision.reason == "api_budget_exhausted"
    assert decision.exit_code == scheduler.EXIT_BUDGET_EXHAUSTED
    assert decision.alert is True


def test_enough_headroom_lets_the_run_start(tmp_path) -> None:
    config = _config(tmp_path, api_run_budget_usd=Decimal("1.50"))
    assert _decide(config, _budget(tmp_path), lambda: Decimal("1.50")).should_run


def test_an_unreadable_ledger_fails_closed(tmp_path) -> None:
    def broken() -> Decimal:
        raise ApiSpendUnavailable("ledger is unreadable")

    config = _config(tmp_path, api_run_budget_usd=Decimal("1.50"))
    decision = _decide(config, _budget(tmp_path), broken)
    assert decision.reason == "api_budget_exhausted"
    assert _decide(config, _budget(tmp_path), None).reason == "api_budget_exhausted"


def test_a_requested_search_does_not_bypass_the_api_ceiling(tmp_path) -> None:
    config = _config(tmp_path, api_run_budget_usd=Decimal("1.50"))
    budget = _budget(tmp_path)
    _spend_the_daily_cadence(budget, config)
    decision = _decide(config, budget, lambda: Decimal("0"), search_requested=True)
    assert decision.should_run is False
    assert decision.reason == "api_budget_exhausted"


def test_the_run_budget_gate_still_comes_first(tmp_path) -> None:
    config = _config(tmp_path, api_run_budget_usd=Decimal("1.50"))
    decision = _decide(config, _budget(tmp_path, renders=0), lambda: Decimal("0"))
    assert decision.reason == "budget_exhausted"


def test_routes_without_claude_calls_ignore_the_api_gate(tmp_path) -> None:
    config = _config(tmp_path)
    assert config.api_run_budget_usd is None
    assert _decide(config, _budget(tmp_path), None).should_run


def test_child_environment_never_carries_anthropic_secrets() -> None:
    source = {
        "PATH": "/usr/bin",
        "HOME": "/Users/test",
        "ANTHROPIC_API_KEY": "sk-ant-api03-" + "A" * 40,
        "ANTHROPIC_AUTH_TOKEN": "token",
        "ANTHROPIC_BASE_URL": "https://example.invalid",
        "anthropic_api_key": "lowercase",
        "ANTHROPIC_MONTHLY_BUDGET_USD": "90",
        "LLM_PROVIDER": "anthropic",
    }
    environment = scheduler.sanitized_environment(source)
    assert not {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "anthropic_api_key",
    } & set(environment)
    assert all("sk-ant-" not in value for value in environment.values())
    assert environment["ANTHROPIC_MONTHLY_BUDGET_USD"] == "90"
    assert environment["LLM_PROVIDER"] == "anthropic"
