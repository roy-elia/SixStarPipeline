"""Make a silent outage visible, since a stopped machine cannot report itself.

Everything runs on one Mac under LaunchAgents. When it sleeps, every worker
stops together and nothing anywhere records that anything is wrong: the logs
simply have no lines, and no line is exactly what a healthy idle cycle also
writes. That is how eleven days went missing between 25 July and 5 August 2026,
and how the machine slept for 39 unbroken hours between 9 and 11 August, taking
a published Short's 72-hour measurement with it.

An alert cannot be sent from inside the outage. It can only be sent afterwards,
which makes the useful signal the *gap*: the first cycle after a wake knows how
long it has been since the previous one, and that is the number worth sending.
A daily heartbeat covers the other direction - if the machine dies for good, the
absence of the daily message is itself the alert.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

HEARTBEAT_FILENAME = "supervisor_heartbeat.json"
#: A gap is only an outage once it is well past a normal cycle. Three cycles of
#: slack absorbs a slow render or a backoff without crying wolf.
OUTAGE_CYCLE_MULTIPLIER = 3.0
#: However short the configured interval is, a gap under this is ordinary.
MIN_OUTAGE_SECONDS = 45.0 * 60.0
#: How often to say "still running" when nothing is wrong.
HEARTBEAT_INTERVAL = timedelta(days=1)
#: Content exhaustion and a spent daily budget are normal cycle outcomes. They
#: prove the route made it through its gates even though no review was created.
#: Everything else non-zero is a route failure worth counting consecutively.
_ROUTE_READY_EXIT_CODES = frozenset({0, 20, 75})


@dataclass(frozen=True, slots=True)
class HeartbeatOutcome:
    """What this cycle should tell the operator, if anything."""

    #: How long the pipeline was not cycling, when that gap was an outage.
    outage_gap: timedelta | None = None
    #: Set when the daily "still running" message is due.
    daily_due: bool = False
    #: The already-scheduled cycle may serve as the one bounded catch-up.
    catch_up_due: bool = False
    #: Approximate scheduled daily windows crossed during the outage.
    missed_publication_windows: int = 0

    @property
    def message(self) -> str | None:
        """The operator-facing line, or None when there is nothing to say."""

        if self.outage_gap is not None:
            hours = self.outage_gap.total_seconds() / 3600.0
            return (
                f"No pipeline cycle ran for {hours:.1f} hours past its scheduled "
                "start. The machine was asleep, off, or the supervisor service "
                "was not running; nothing was discovered or published in that "
                "window. Cycling has resumed."
            )
        if self.daily_due:
            return "Pipeline supervisor is running; cycles are landing normally."
        return None

    @property
    def level(self) -> str:
        """Severity for the notifier."""

        return "error" if self.outage_gap is not None else "info"


@dataclass(frozen=True, slots=True)
class SupervisorCycleState:
    """Secret-free result of the latest supervised publishing cycle."""

    last_cycle_at: datetime | None
    last_productive_cycle_at: datetime | None
    last_route_ready_at: datetime | None
    last_exit_code: int | None
    consecutive_route_failures: int
    last_catch_up_at: datetime | None
    missed_publication_windows: int
    next_cycle_due_at: datetime | None = None

    def as_dict(self, *, now: datetime | None = None) -> dict[str, object]:
        instant = _utc(now or datetime.now(timezone.utc))

        def age(value: datetime | None) -> float | None:
            if value is None:
                return None
            return max(0.0, (instant - value).total_seconds())

        return {
            "last_cycle_at": (
                self.last_cycle_at.isoformat() if self.last_cycle_at else None
            ),
            "last_cycle_age_seconds": age(self.last_cycle_at),
            "next_cycle_due_at": (
                self.next_cycle_due_at.isoformat()
                if self.next_cycle_due_at
                else None
            ),
            # Lateness past the time the supervisor said the next cycle would
            # start, the same reference the outage alert uses. Falls back to
            # the start-to-start age when no due time was recorded.
            "cycle_overdue_seconds": age(
                _cycle_reference(self.last_cycle_at, self.next_cycle_due_at)
            ),
            "last_productive_cycle_at": (
                self.last_productive_cycle_at.isoformat()
                if self.last_productive_cycle_at
                else None
            ),
            "last_productive_cycle_age_seconds": age(
                self.last_productive_cycle_at
            ),
            "last_route_ready_at": (
                self.last_route_ready_at.isoformat()
                if self.last_route_ready_at
                else None
            ),
            "last_route_ready_age_seconds": age(self.last_route_ready_at),
            "last_exit_code": self.last_exit_code,
            "consecutive_route_failures": self.consecutive_route_failures,
            "last_catch_up_at": (
                self.last_catch_up_at.isoformat() if self.last_catch_up_at else None
            ),
            "missed_publication_windows": self.missed_publication_windows,
        }


def _cycle_reference(
    last_cycle: datetime | None,
    next_due: datetime | None,
) -> datetime | None:
    """Return the instant from which a missing cycle counts as late.

    A due time older than the last cycle start is left over from an earlier
    cycle and is ignored.
    """

    if next_due is not None and (last_cycle is None or next_due >= last_cycle):
        return next_due
    return last_cycle


class SupervisorHeartbeat:
    """Track when cycles actually happen, and report the gaps between them."""

    def __init__(
        self,
        runs_dir: Path,
        *,
        interval_seconds: float,
        filename: str = HEARTBEAT_FILENAME,
    ) -> None:
        self.path = Path(runs_dir) / filename
        self.outage_threshold = timedelta(
            seconds=max(
                MIN_OUTAGE_SECONDS,
                float(interval_seconds) * OUTAGE_CYCLE_MULTIPLIER,
            )
        )

    def observe_cycle(self, *, now: datetime | None = None) -> HeartbeatOutcome:
        """Record that a cycle is running now and report what it revealed."""

        instant = _utc(now or datetime.now(timezone.utc))
        state = self._read()
        last_cycle = _parse(state.get("last_cycle_at"))
        last_daily = _parse(state.get("last_daily_at"))
        next_due = _parse(state.get("next_cycle_due_at"))

        # The supervisor deliberately waits up to two hours between cycles
        # (no-candidate backoff, retry cadence) and a cycle can itself run for
        # most of an hour (render plus approval wait). Measured start to start,
        # both read as an outage. When the previous cycle finished and said when
        # the next one was due, only lateness past that time is an outage. A
        # cycle that never finished leaves no due time, so the start-to-start
        # gap still catches a supervisor that died or slept mid-cycle.
        reference = _cycle_reference(last_cycle, next_due)
        outage: timedelta | None = None
        missed_windows = 0
        if reference is not None:
            gap = instant - reference
            # A clock that moved backwards is not an outage.
            if gap >= self.outage_threshold:
                outage = gap
                # The production schedule is daily. Count calendar boundaries,
                # minimum one, without inventing extra work for each missed day.
                missed_windows = max(1, (instant.date() - reference.date()).days)

        daily_due = last_daily is None or instant - last_daily >= HEARTBEAT_INTERVAL
        state.pop("next_cycle_due_at", None)
        state.update(
            {
                "last_cycle_at": instant.isoformat(),
                "last_daily_at": (
                    instant.isoformat()
                    if daily_due or outage is not None
                    else (last_daily.isoformat() if last_daily else instant.isoformat())
                ),
                "missed_publication_windows": (
                    _non_negative_int(state.get("missed_publication_windows"))
                    + missed_windows
                ),
            }
        )
        self._write(state)
        # An outage report is the day's message; do not send both at once.
        return HeartbeatOutcome(
            outage_gap=outage,
            daily_due=daily_due and outage is None,
            catch_up_due=outage is not None,
            missed_publication_windows=missed_windows,
        )

    def expect_next_cycle(
        self,
        delay_seconds: float,
        *,
        now: datetime | None = None,
    ) -> None:
        """Record when the supervisor has scheduled its next cycle to start."""

        instant = _utc(now or datetime.now(timezone.utc))
        state = self._read()
        state["next_cycle_due_at"] = (
            instant + timedelta(seconds=max(0.0, float(delay_seconds)))
        ).isoformat()
        self._write(state)

    def record_cycle_outcome(
        self,
        exit_code: int,
        *,
        now: datetime | None = None,
        catch_up: bool = False,
    ) -> SupervisorCycleState:
        """Record whether a completed loop proved the route operational.

        This stays in the heartbeat file because it already has the correct
        lifecycle, permissions and one-writer ownership. A live PID is liveness;
        this result is readiness. Keeping both lets Operations tell them apart.
        """

        instant = _utc(now or datetime.now(timezone.utc))
        state = self._read()
        prior_failures = _non_negative_int(state.get("consecutive_route_failures"))
        route_ready = route_exit_is_ready(exit_code)
        consecutive_failures = 0 if route_ready else prior_failures + 1
        state.update(
            {
                "last_exit_code": int(exit_code),
                "consecutive_route_failures": consecutive_failures,
                "last_route_ready_at": (
                    instant.isoformat()
                    if route_ready
                    else state.get("last_route_ready_at")
                ),
                "last_productive_cycle_at": (
                    instant.isoformat()
                    if exit_code == 0
                    else state.get("last_productive_cycle_at")
                ),
                "last_catch_up_at": (
                    instant.isoformat()
                    if catch_up
                    else state.get("last_catch_up_at")
                ),
            }
        )
        self._write(state)
        return self.cycle_state()

    def cycle_state(self) -> SupervisorCycleState:
        """Read the current public cycle result, tolerating old state files."""

        state = self._read()
        exit_code = state.get("last_exit_code")
        return SupervisorCycleState(
            last_cycle_at=_parse(state.get("last_cycle_at")),
            last_productive_cycle_at=_parse(
                state.get("last_productive_cycle_at")
            ),
            last_route_ready_at=_parse(state.get("last_route_ready_at")),
            last_exit_code=(
                int(exit_code)
                if isinstance(exit_code, int) and not isinstance(exit_code, bool)
                else None
            ),
            consecutive_route_failures=_non_negative_int(
                state.get("consecutive_route_failures")
            ),
            last_catch_up_at=_parse(state.get("last_catch_up_at")),
            missed_publication_windows=_non_negative_int(
                state.get("missed_publication_windows")
            ),
            next_cycle_due_at=_parse(state.get("next_cycle_due_at")),
        )

    def _read(self) -> dict[str, object]:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return payload if isinstance(payload, dict) else {}

    def _write(self, payload: dict[str, object]) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            self.path.chmod(0o600)
        except OSError:
            # Liveness reporting must never be what stops a cycle from running.
            pass


def _parse(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return _utc(datetime.fromisoformat(value))
    except ValueError:
        return None


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _non_negative_int(value: object) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        return max(0, value)
    return 0


def route_exit_is_ready(exit_code: int) -> bool:
    """Say whether a cycle result proves the route passed its hard gates."""

    return exit_code in _ROUTE_READY_EXIT_CODES


__all__ = [
    "HEARTBEAT_FILENAME",
    "HeartbeatOutcome",
    "SupervisorHeartbeat",
    "SupervisorCycleState",
    "route_exit_is_ready",
]
