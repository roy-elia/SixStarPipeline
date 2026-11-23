"""A stopped machine cannot report itself, so the gap has to be reported after."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from services.uptime_heartbeat import SupervisorHeartbeat

START = datetime(2026, 8, 9, 9, 0, tzinfo=timezone.utc)


def _heartbeat(tmp_path: Path, interval_seconds: float = 900.0) -> SupervisorHeartbeat:
    return SupervisorHeartbeat(tmp_path, interval_seconds=interval_seconds)


def test_the_first_cycle_after_a_long_sleep_reports_the_gap(tmp_path: Path) -> None:
    """The real outage: 2026-08-09 23:48 to 2026-08-11 14:38, 39 hours.

    Nothing could be sent while it was happening. The one moment the outage is
    reportable is the cycle that follows it.
    """

    heartbeat = _heartbeat(tmp_path)
    assert heartbeat.observe_cycle(now=START).outage_gap is None

    outcome = heartbeat.observe_cycle(now=START + timedelta(hours=39))

    assert outcome.outage_gap == timedelta(hours=39)
    assert outcome.level == "error"
    assert "39.0 hours" in (outcome.message or "")
    assert outcome.catch_up_due is True
    assert outcome.missed_publication_windows == 2


def test_an_ordinary_cycle_says_nothing(tmp_path: Path) -> None:
    heartbeat = _heartbeat(tmp_path)
    heartbeat.observe_cycle(now=START)

    outcome = heartbeat.observe_cycle(now=START + timedelta(minutes=15))

    assert outcome.outage_gap is None
    assert outcome.daily_due is False
    assert outcome.message is None


def test_a_slow_cycle_is_not_an_outage(tmp_path: Path) -> None:
    """A render plus the no-candidate backoff runs long without anything wrong."""

    heartbeat = _heartbeat(tmp_path)
    heartbeat.observe_cycle(now=START)

    assert heartbeat.observe_cycle(
        now=START + timedelta(minutes=40)
    ).outage_gap is None


def test_the_daily_message_confirms_the_machine_is_alive(tmp_path: Path) -> None:
    """If the Mac dies for good, the missing daily message is the alert."""

    heartbeat = _heartbeat(tmp_path)
    assert heartbeat.observe_cycle(now=START).daily_due is True

    # Cycle normally for a day, so nothing here counts as a gap.
    due_again: list[timedelta] = []
    for step in range(1, 24 * 4 + 2):
        offset = timedelta(minutes=15 * step)
        outcome = heartbeat.observe_cycle(now=START + offset)
        assert outcome.outage_gap is None
        if outcome.daily_due:
            due_again.append(offset)

    assert due_again == [timedelta(hours=24)]


def test_an_outage_report_replaces_the_daily_message(tmp_path: Path) -> None:
    """One message about the same day, and the outage is the one worth sending."""

    heartbeat = _heartbeat(tmp_path)
    heartbeat.observe_cycle(now=START)

    outcome = heartbeat.observe_cycle(now=START + timedelta(hours=39))

    assert outcome.outage_gap is not None
    assert outcome.daily_due is False


def test_state_survives_a_restart(tmp_path: Path) -> None:
    """launchd restarts the supervisor; the gap must outlive the process."""

    _heartbeat(tmp_path).observe_cycle(now=START)

    outcome = _heartbeat(tmp_path).observe_cycle(now=START + timedelta(hours=39))

    assert outcome.outage_gap == timedelta(hours=39)


def test_unreadable_state_does_not_stop_a_cycle(tmp_path: Path) -> None:
    (tmp_path / "supervisor_heartbeat.json").write_text("{ not json", encoding="utf-8")

    outcome = _heartbeat(tmp_path).observe_cycle(now=START)

    assert outcome.outage_gap is None


def test_a_backwards_clock_is_not_an_outage(tmp_path: Path) -> None:
    heartbeat = _heartbeat(tmp_path)
    heartbeat.observe_cycle(now=START)

    assert heartbeat.observe_cycle(
        now=START - timedelta(hours=5)
    ).outage_gap is None


def test_cycle_outcomes_separate_liveness_from_route_readiness(tmp_path: Path) -> None:
    heartbeat = _heartbeat(tmp_path)
    heartbeat.observe_cycle(now=START)

    failed = heartbeat.record_cycle_outcome(21, now=START + timedelta(minutes=1))
    failed_twice = heartbeat.record_cycle_outcome(
        21,
        now=START + timedelta(minutes=16),
    )

    assert failed.consecutive_route_failures == 1
    assert failed_twice.consecutive_route_failures == 2
    assert failed_twice.last_productive_cycle_at is None
    assert failed_twice.last_route_ready_at is None
    assert failed_twice.last_exit_code == 21

    recovered = heartbeat.record_cycle_outcome(
        0,
        now=START + timedelta(minutes=31),
    )
    assert recovered.consecutive_route_failures == 0
    assert recovered.last_route_ready_at == START + timedelta(minutes=31)
    assert recovered.last_productive_cycle_at == START + timedelta(minutes=31)


def test_expected_empty_and_budget_cycles_prove_route_readiness(tmp_path: Path) -> None:
    heartbeat = _heartbeat(tmp_path)
    heartbeat.record_cycle_outcome(21, now=START)

    no_candidate = heartbeat.record_cycle_outcome(
        20,
        now=START + timedelta(minutes=15),
    )
    budget_spent = heartbeat.record_cycle_outcome(
        75,
        now=START + timedelta(minutes=30),
    )

    assert no_candidate.consecutive_route_failures == 0
    assert no_candidate.last_productive_cycle_at is None
    assert budget_spent.consecutive_route_failures == 0
    assert budget_spent.last_route_ready_at == START + timedelta(minutes=30)


def test_cycle_state_reports_safe_ages(tmp_path: Path) -> None:
    heartbeat = _heartbeat(tmp_path)
    heartbeat.observe_cycle(now=START)
    state = heartbeat.record_cycle_outcome(0, now=START + timedelta(minutes=1))

    payload = state.as_dict(now=START + timedelta(minutes=11))

    assert payload["last_productive_cycle_age_seconds"] == 600
    assert payload["last_cycle_age_seconds"] == 660


def test_cycle_state_measures_overdue_from_the_scheduled_cycle(
    tmp_path: Path,
) -> None:
    heartbeat = _heartbeat(tmp_path)
    heartbeat.observe_cycle(now=START)
    heartbeat.expect_next_cycle(3600, now=START + timedelta(minutes=10))

    payload = heartbeat.cycle_state().as_dict(now=START + timedelta(minutes=80))
    not_due = heartbeat.cycle_state().as_dict(now=START + timedelta(minutes=30))

    assert payload["next_cycle_due_at"] == (
        START + timedelta(minutes=70)
    ).isoformat()
    assert payload["last_cycle_age_seconds"] == 4800
    assert payload["cycle_overdue_seconds"] == 600
    assert not_due["cycle_overdue_seconds"] == 0


def test_cycle_state_overdue_falls_back_to_cycle_age(tmp_path: Path) -> None:
    heartbeat = _heartbeat(tmp_path)
    heartbeat.observe_cycle(now=START)

    payload = heartbeat.cycle_state().as_dict(now=START + timedelta(minutes=50))

    assert payload["next_cycle_due_at"] is None
    assert payload["cycle_overdue_seconds"] == 3000


def test_post_wake_cycle_is_the_only_catch_up_cycle(tmp_path: Path) -> None:
    heartbeat = _heartbeat(tmp_path)
    heartbeat.observe_cycle(now=START)
    wake = heartbeat.observe_cycle(now=START + timedelta(hours=39))
    heartbeat.record_cycle_outcome(
        20,
        now=START + timedelta(hours=39, minutes=1),
        catch_up=wake.catch_up_due,
    )

    ordinary = heartbeat.observe_cycle(now=START + timedelta(hours=39, minutes=15))
    state = heartbeat.cycle_state()

    assert ordinary.catch_up_due is False
    assert state.last_catch_up_at == START + timedelta(hours=39, minutes=1)
    assert state.missed_publication_windows == 2


def test_a_planned_backoff_is_not_an_outage(tmp_path: Path) -> None:
    """The supervisor's own no-candidate backoff reaches two hours.

    Measured start to start, a 10-minute cycle followed by a planned 60-minute
    wait read as "no cycle ran for 1.2 hours, the machine was asleep".
    """

    heartbeat = _heartbeat(tmp_path)
    heartbeat.observe_cycle(now=START)
    heartbeat.expect_next_cycle(7200, now=START + timedelta(minutes=10))

    outcome = heartbeat.observe_cycle(now=START + timedelta(minutes=131))

    assert outcome.outage_gap is None
    assert outcome.catch_up_due is False


def test_a_long_cycle_that_finished_is_not_an_outage(tmp_path: Path) -> None:
    """A render plus a reviewer's approval wait can hold one cycle for an hour."""

    heartbeat = _heartbeat(tmp_path)
    heartbeat.observe_cycle(now=START)
    heartbeat.expect_next_cycle(900, now=START + timedelta(minutes=70))

    assert heartbeat.observe_cycle(
        now=START + timedelta(minutes=86)
    ).outage_gap is None


def test_lateness_past_the_planned_start_is_reported(tmp_path: Path) -> None:
    heartbeat = _heartbeat(tmp_path)
    heartbeat.observe_cycle(now=START)
    heartbeat.expect_next_cycle(3600, now=START + timedelta(minutes=10))

    outcome = heartbeat.observe_cycle(now=START + timedelta(hours=5, minutes=10))

    assert outcome.outage_gap == timedelta(hours=4)
    assert "4.0 hours past its scheduled start" in (outcome.message or "")
    assert outcome.catch_up_due is True


def test_a_cycle_that_never_finished_falls_back_to_the_start_gap(
    tmp_path: Path,
) -> None:
    """A supervisor killed or asleep mid-cycle never records a due time.

    The due time from the cycle before must not hide that.
    """

    heartbeat = _heartbeat(tmp_path)
    heartbeat.observe_cycle(now=START)
    heartbeat.expect_next_cycle(7200, now=START + timedelta(minutes=10))
    heartbeat.observe_cycle(now=START + timedelta(minutes=130))

    outcome = heartbeat.observe_cycle(now=START + timedelta(hours=6))

    assert outcome.outage_gap == timedelta(hours=6) - timedelta(minutes=130)
