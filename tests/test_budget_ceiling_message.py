"""Tests that a blocked cycle says which ceiling stopped it, and what it bought.

"Daily budget ceiling blocks discovery" reads as a spend warning on a pipeline
that spends nothing: the LLM is local and the scraper is free. It sent the
operator looking for a bill for a week while the real story - renders being
consumed by failures - stayed invisible.
"""

from __future__ import annotations

from datetime import date

import pytest

import scheduler
from services.run_budget import BudgetExceeded


def _exceeded(resource: str = "renders") -> BudgetExceeded:
    return BudgetExceeded(date(2026, 8, 17), resource, 1, 0)


def test_the_message_names_the_ceiling_that_actually_stopped_the_cycle() -> None:
    message = scheduler.budget_ceiling_message(_exceeded("renders"), used=10, limit=10)

    assert "render" in message.casefold()
    assert "10/10" in message


def test_a_different_ceiling_is_named_differently() -> None:
    """Scraper runs and renders are different problems with different fixes."""

    message = scheduler.budget_ceiling_message(
        _exceeded("scraper runs"), used=20, limit=20
    )

    assert "scraper runs" in message.casefold()
    assert "render" not in message.casefold()


def test_it_reports_what_the_ceiling_bought() -> None:
    """Ten renders and zero posts is the whole story, and it fits on one line."""

    message = scheduler.budget_ceiling_message(
        _exceeded("renders"), used=10, limit=10, posts_today=0
    )

    assert "0 posted" in message.casefold() or "0 posts" in message.casefold()


def test_posts_are_omitted_rather_than_guessed_when_unknown() -> None:
    message = scheduler.budget_ceiling_message(_exceeded("renders"), used=10, limit=10)

    assert "post" not in message.casefold()


def test_it_says_the_ceiling_is_daily_so_nobody_reads_it_as_permanent() -> None:
    message = scheduler.budget_ceiling_message(
        _exceeded("renders"), used=10, limit=10, posts_today=0
    )

    assert "resets" in message.casefold()


def test_it_does_not_call_a_local_render_a_cost() -> None:
    """Nothing here is billed; calling it spend is what caused the confusion."""

    message = scheduler.budget_ceiling_message(
        _exceeded("renders"), used=10, limit=10, posts_today=0
    )
    lowered = message.casefold()

    assert "budget" not in lowered
    assert "$" not in message
    assert "spend" not in lowered
    assert "cost" not in lowered


@pytest.mark.parametrize("used,limit", [(10, 10), (20, 20), (3, 10)])
def test_the_counts_are_reported_as_given(used: int, limit: int) -> None:
    message = scheduler.budget_ceiling_message(_exceeded(), used=used, limit=limit)

    assert f"{used}/{limit}" in message


def _config(tmp_path, **overrides):
    from models import Platform
    from services.run_budget import BudgetAmounts

    params = dict(
        once=True, dry_run=False, interval_seconds=60.0, jitter_seconds=0.0,
        timeout_seconds=10.0, terminate_grace_seconds=1.0,
        lock_path=tmp_path / "scheduler.lock", pipeline_args=("--accounts", "a"),
        reservation=BudgetAmounts(scraper_usd="0", scraper_runs=0, renders=1),
        runs_per_day=1, max_posts_per_destination=2,
        post_destination=Platform.TIKTOK, budget_db_path=tmp_path / "b.sqlite",
        # The machine-saturation gate runs first and would mask the ceiling this
        # test is about.
        resource_preflight_enabled=False,
    )
    params.update(overrides)
    return scheduler.SchedulerConfig(**params)


def test_a_blocked_cycle_reports_the_render_ceiling_in_the_new_wording(
    tmp_path,
) -> None:
    """End to end: the decision an operator actually receives."""

    from datetime import datetime, timezone
    from services.run_budget import DailyCeilings, RunBudget

    now = datetime(2026, 8, 17, 15, 0, tzinfo=timezone.utc)
    budget = RunBudget(
        tmp_path / "b.sqlite",
        DailyCeilings(scraper_usd="1.00", scraper_runs=9, renders=2, publish_attempts=9),
        clock=lambda: now,
    )
    config = _config(tmp_path)
    budget.reserve(config.reservation)
    budget.reserve(config.reservation)

    decision = scheduler.evaluate_cycle(
        config, budget, posts_today=lambda *_: 0, now=now
    )

    assert decision.reason == "budget_exhausted"
    assert "2/2 renders used today" in decision.message
    assert "budget" not in decision.message.casefold()


def test_the_alert_title_does_not_read_as_a_bill() -> None:
    """"Budget reached" is what sent the operator looking for an invoice."""

    from services.telegram_format import Severity, event_from_kind

    event = event_from_kind("budget_exhausted", "2/2 renders used today, 0 posted.")

    assert event.severity is Severity.WARNING
    assert "budget" not in event.title.casefold()
    assert "ceiling" in event.title.casefold()


def test_the_child_rejection_notice_also_names_a_ceiling_not_a_budget() -> None:
    alerts: list[tuple[str, str]] = []
    scheduler._notify_child_outcome(
        lambda kind, message: alerts.append((kind, message)),
        scheduler.EXIT_BUDGET_EXHAUSTED,
    )

    assert alerts
    assert "budget" not in alerts[0][1].casefold()
