"""Wire the reservation TTL to the deadline at which the scheduler kills a child."""

import pathlib
import sys

SCHED = pathlib.Path("scheduler.py")

CONST_OLD = "EXIT_TIMEOUT = 124\n"
CONST_NEW = (
    "EXIT_TIMEOUT = 124\n"
    "# Safety margin so a child about to be killed is never treated as orphaned.\n"
    "RESERVATION_TTL_MARGIN_SECONDS = 300.0\n"
)

FUNC_ANCHOR = "def _notify_child_outcome(notify: NotifyHook, return_code: int) -> None:\n"
FUNC_NEW = '''def _reservation_ttl_seconds(config) -> float:
    """Age past which a still-'reserved' row cannot belong to a live child.

    Every child this scheduler starts is SIGTERMed at ``--timeout`` and SIGKILLed
    ``--terminate-grace`` later, and it reserves budget only after starting. A
    reservation older than that was orphaned by a kill that outran the child's
    own cleanup, so it must stop holding part of the day's ceiling.
    """

    return (
        config.timeout_seconds
        + config.terminate_grace_seconds
        + RESERVATION_TTL_MARGIN_SECONDS
    )


'''

BUILD_OLD = "    budget = RunBudget(invocation.budget_db_path, ceilings, clock=clock)\n"
BUILD_NEW = (
    "    budget = RunBudget(\n"
    "        invocation.budget_db_path,\n"
    "        ceilings,\n"
    "        clock=clock,\n"
    "        reservation_ttl_seconds=_reservation_ttl_seconds(config),\n"
    "    )\n"
)

SLOT_OLD = (
    "              AND created_at >= ? AND created_at < ?\n"
    '            """,\n'
    "            (slot_start.isoformat(), slot_end.isoformat()),\n"
)
SLOT_NEW = (
    "              AND created_at >= ? AND created_at < ?\n"
    "              AND (state = 'committed' OR ? IS NULL OR created_at >= ?)\n"
    '            """,\n'
    "            (\n"
    "                slot_start.isoformat(),\n"
    "                slot_end.isoformat(),\n"
    "                _stale_before(budget, utc_now),\n"
    "                _stale_before(budget, utc_now),\n"
    "            ),\n"
)
SLOT_HELPER = '''def _stale_before(budget: RunBudget, utc_now: datetime) -> str | None:
    """Cutoff below which a reserved row no longer holds a cadence slot either."""

    ttl_seconds = budget.reservation_ttl_seconds
    if ttl_seconds is None:
        return None
    return (utc_now - timedelta(seconds=ttl_seconds)).isoformat()


'''

src = SCHED.read_text()
if "RESERVATION_TTL_MARGIN_SECONDS" in src:
    print("wiring: already patched")
else:
    for label, old in (("constant", CONST_OLD), ("function anchor", FUNC_ANCHOR),
                       ("RunBudget construction", BUILD_OLD)):
        if src.count(old) != 1:
            print("wiring: NOT PATCHED - %s matched %d times" % (label, src.count(old)))
            sys.exit(1)
    src = src.replace(CONST_OLD, CONST_NEW, 1)
    src = src.replace(FUNC_ANCHOR, FUNC_NEW + FUNC_ANCHOR, 1)
    src = src.replace(BUILD_OLD, BUILD_NEW, 1)
    if src.count(SLOT_OLD) == 1 and "timedelta" in src and "datetime" in src:
        src = src.replace(SLOT_OLD, SLOT_NEW, 1)
        src = src.replace(FUNC_NEW, SLOT_HELPER + FUNC_NEW, 1)
        slot = "and the cadence-slot query"
    else:
        slot = "(cadence-slot query left alone: its SQL does not match)"
    compile(src, str(SCHED), "exec")
    SCHED.write_text(src)
    print("wiring: patched scheduler.py " + slot)

TESTS = pathlib.Path("tests/test_run_budget.py")
BLOCK = '''

def test_reservation_ttl_outlives_the_child_kill_deadline() -> None:
    class _Deadline:
        timeout_seconds = 1800.0
        terminate_grace_seconds = 10.0

    ttl = scheduler._reservation_ttl_seconds(_Deadline())

    assert ttl > _Deadline.timeout_seconds + _Deadline.terminate_grace_seconds
'''

tsrc = TESTS.read_text()
if "_reservation_ttl_seconds" in tsrc:
    print("wiring test: already present")
else:
    tsrc = tsrc.rstrip("\n") + "\n" + BLOCK
    compile(tsrc, str(TESTS), "exec")
    TESTS.write_text(tsrc)
    print("wiring test: appended 1 case")
