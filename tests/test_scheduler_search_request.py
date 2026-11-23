"""Tests that an operator's /search only overrides the gate it is entitled to.

A typed request may skip the daily cadence, because "run it now instead of
tomorrow" is exactly what the operator asked for. It may not skip the money
ceiling or the posting window: those exist to bound what an unattended pipeline
can spend and when it can post, and a chat message is not authorization to
cross either.
"""

from __future__ import annotations

from datetime import datetime, time, timezone

import scheduler
from models import Platform
from services.run_budget import BudgetAmounts, DailyCeilings, RunBudget


NOW = datetime(2026, 7, 12, 15, 30, tzinfo=timezone.utc)


def _config(tmp_path, **overrides) -> scheduler.SchedulerConfig:
    params = dict(
        once=True,
        dry_run=False,
        interval_seconds=60.0,
        jitter_seconds=0.0,
        timeout_seconds=10.0,
        terminate_grace_seconds=1.0,
        lock_path=tmp_path / "scheduler.lock",
        pipeline_args=("--accounts", "example_creator_b"),
        reservation=BudgetAmounts(scraper_usd="0.05", scraper_runs=1, renders=1),
        runs_per_day=1,
        max_posts_per_destination=2,
        post_destination=Platform.TIKTOK,
        budget_db_path=tmp_path / "run_budget.sqlite",
        # Off unless a test is about it. The gate reads the host's real load
        # average, so leaving it on makes every gate assertion below depend on
        # how busy the machine happens to be - and running this suite is itself
        # enough load to trip it.
        resource_preflight_enabled=False,
    )
    params.update(overrides)
    return scheduler.SchedulerConfig(**params)


def _budget(tmp_path, **ceilings) -> RunBudget:
    values = dict(scraper_usd="1.00", scraper_runs=4, renders=3, publish_attempts=2)
    values.update(ceilings)
    return RunBudget(tmp_path / "b.sqlite", DailyCeilings(**values), clock=lambda: NOW)


def _spend_the_daily_cadence(budget: RunBudget, config) -> None:
    budget.reserve(config.reservation)


def test_the_daily_cadence_still_stops_an_unrequested_cycle(tmp_path) -> None:
    config = _config(tmp_path)
    budget = _budget(tmp_path)
    _spend_the_daily_cadence(budget, config)

    decision = scheduler.evaluate_cycle(
        config, budget, posts_today=lambda *_: 0, now=NOW
    )

    assert decision.should_run is False
    assert decision.reason == "cadence_met"


def test_a_requested_search_runs_despite_the_daily_cadence(tmp_path) -> None:
    config = _config(tmp_path)
    budget = _budget(tmp_path)
    _spend_the_daily_cadence(budget, config)

    decision = scheduler.evaluate_cycle(
        config,
        budget,
        posts_today=lambda *_: 0,
        now=NOW,
        search_requested=True,
    )

    assert decision.should_run is True
    assert decision.reason == "ok"


def test_a_requested_search_does_not_cross_the_budget_ceiling(tmp_path) -> None:
    """The money gate is not something a chat message may override."""

    config = _config(tmp_path)
    budget = _budget(tmp_path, scraper_usd="0.00", scraper_runs=0)

    decision = scheduler.evaluate_cycle(
        config,
        budget,
        posts_today=lambda *_: 0,
        now=NOW,
        search_requested=True,
    )

    assert decision.should_run is False
    assert decision.reason != "ok"


def test_a_requested_search_does_not_open_a_closed_posting_window(tmp_path) -> None:
    """Discovery feeds publishing, so it stays inside the window publishing obeys."""

    config = _config(
        tmp_path,
        posting_window_enabled=True,
        posting_window_start=time(23, 0),
        posting_window_end=time(23, 30),
    )

    decision = scheduler.evaluate_cycle(
        config,
        _budget(tmp_path),
        posts_today=lambda *_: 0,
        now=NOW,
        search_requested=True,
    )

    assert decision.should_run is False
    assert decision.reason == "posting_window_closed"


def test_a_requested_search_does_not_lift_the_daily_post_cap(tmp_path) -> None:
    config = _config(tmp_path, max_posts_per_destination=1)

    decision = scheduler.evaluate_cycle(
        config,
        _budget(tmp_path),
        posts_today=lambda *_: 5,
        now=NOW,
        search_requested=True,
    )

    assert decision.should_run is False
    assert decision.reason == "frequency_capped"


class _FakeRequests:
    """Stands in for the registry's request store."""

    def __init__(self, pending: list[dict[str, object]]) -> None:
        self._pending = pending
        self.consumed: list[int] = []

    def pending_requests(self, *, limit: int = 20) -> list[dict[str, object]]:
        return [row for row in self._pending if row["id"] not in self.consumed]

    def mark_request_consumed(self, request_id: int) -> None:
        self.consumed.append(request_id)


def _search_request(request_id: int = 1) -> dict[str, object]:
    return {"id": request_id, "action": "search_videos", "query": "alcaraz backhand"}


def test_a_pending_search_lets_a_cadence_blocked_cycle_run(tmp_path) -> None:
    config = _config(tmp_path)
    budget = _budget(tmp_path)
    _spend_the_daily_cadence(budget, config)
    requests = _FakeRequests([_search_request()])
    ran: list[bool] = []

    scheduler.run_scheduled_cycle(
        config,
        budget,
        notify=lambda kind, message: None,
        posts_today=lambda *_: 0,
        now=NOW,
        run=lambda *_: ran.append(True) or 0,
        request_store=requests,
    )

    assert ran == [True]
    assert requests.consumed == [1]


def test_a_request_survives_a_cycle_it_could_not_unblock(tmp_path) -> None:
    """Burning the request on a budget-blocked cycle would lose the operator's ask."""

    config = _config(tmp_path)
    budget = _budget(tmp_path, scraper_usd="0.00", scraper_runs=0)
    requests = _FakeRequests([_search_request()])
    ran: list[bool] = []

    scheduler.run_scheduled_cycle(
        config,
        budget,
        notify=lambda kind, message: None,
        posts_today=lambda *_: 0,
        now=NOW,
        run=lambda *_: ran.append(True) or 0,
        request_store=requests,
    )

    assert ran == []
    assert requests.consumed == []


def test_only_search_requests_move_the_discovery_gate(tmp_path) -> None:
    """A pending /retry must not silently start a paid discovery run."""

    config = _config(tmp_path)
    budget = _budget(tmp_path)
    _spend_the_daily_cadence(budget, config)
    requests = _FakeRequests(
        [{"id": 9, "action": "retry_video", "video_id": "a1b2c3"}]
    )
    ran: list[bool] = []

    scheduler.run_scheduled_cycle(
        config,
        budget,
        notify=lambda kind, message: None,
        posts_today=lambda *_: 0,
        now=NOW,
        run=lambda *_: ran.append(True) or 0,
        request_store=requests,
    )

    assert ran == []
    assert requests.consumed == []


def test_no_request_store_leaves_the_gate_exactly_as_it_was(tmp_path) -> None:
    config = _config(tmp_path)
    budget = _budget(tmp_path)
    _spend_the_daily_cadence(budget, config)
    ran: list[bool] = []

    scheduler.run_scheduled_cycle(
        config,
        budget,
        notify=lambda kind, message: None,
        posts_today=lambda *_: 0,
        now=NOW,
        run=lambda *_: ran.append(True) or 0,
    )

    assert ran == []
