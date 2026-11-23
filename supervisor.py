"""Unattended scheduler-to-Telegram orchestration for the video pipeline.

The supervisor closes the manual gap between a budgeted discovery cycle and the
approval worker. It never approves content itself: every successful discovery
still pauses at LangGraph's interrupt and requires an authorized Telegram
Approve or Reject callback before publication can continue.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shlex
import signal
import subprocess
import sys
import time
import traceback
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence
from uuid import uuid4

from services.uptime_heartbeat import (
    HeartbeatOutcome,
    SupervisorHeartbeat,
    route_exit_is_ready,
)
from services.uptime_ping import UptimePing
from services.source_supply import (
    latest_discovery_failure_reasons,
    latest_pipeline_failure_code,
    tournament_activity_is_high,
)
from services.failure_policy import scheduler_retry_delay
from scheduler import (
    AlreadyRunningError,
    DEFAULT_PIPELINE_ARGS,
    EXIT_BUDGET_EXHAUSTED,
    EXIT_PIPELINE_ERROR,
    EXIT_PIPELINE_NO_SUITABLE_VIDEO,
    EXIT_TIMEOUT,
    PROJECT_DIR,
    default_notifier,
    run_subprocess,
    sanitized_environment,
    single_instance_lock,
)


SCHEDULER_SCRIPT = PROJECT_DIR / "scheduler.py"
APPROVAL_WORKER_SCRIPT = PROJECT_DIR / "approval_worker.py"
FEEDBACK_WORKER_SCRIPT = PROJECT_DIR / "feedback_worker.py"
PERFORMANCE_WORKER_SCRIPT = PROJECT_DIR / "performance_worker.py"
PUBLISH_QUEUE_WORKER_SCRIPT = PROJECT_DIR / "publish_queue_worker.py"
SOURCE_HEALTH_WORKER_SCRIPT = PROJECT_DIR / "source_health_worker.py"
SOURCE_PROSPECT_WORKER_SCRIPT = PROJECT_DIR / "source_prospect_worker.py"
COMPETITOR_WORKER_SCRIPT = PROJECT_DIR / "competitor_worker.py"
YOUTUBE_OAUTH_HEALTH_WORKER_SCRIPT = PROJECT_DIR / "youtube_oauth_health_worker.py"
TIKTOK_HANDOFF_WORKER_SCRIPT = PROJECT_DIR / "tiktok_handoff_worker.py"
OPERATIONS_SCRIPT = PROJECT_DIR / "operations.py"
DEFAULT_SUPERVISOR_LOCK = PROJECT_DIR / "runs" / "supervisor.lock"
DEFAULT_SCHEDULER_LOCK = PROJECT_DIR / "runs" / "scheduler.lock"
#: Used when an agent was installed without --ping-slug. One unnamed check is
#: still better than none; naming the route is what tells two agents apart.
DEFAULT_PING_SLUG = "supervisor"
DEFAULT_FEEDBACK_LOG = PROJECT_DIR / "runs" / "telegram_feedback_worker.log"
DEFAULT_FEEDBACK_LOCK = PROJECT_DIR / "runs" / "feedback_worker.lock"
DEFAULT_OPERATIONS_LOG = PROJECT_DIR / "runs" / "operations_dashboard.log"
EXIT_SUPERVISOR_ERROR = 70
EXIT_ALREADY_RUNNING = 73
EXIT_NO_PENDING_APPROVAL = 22
EXIT_NO_ACTIVE_SOURCES = 23
EXIT_OAUTH_UNHEALTHY_ALERT = 24
EXIT_OAUTH_UNHEALTHY_SILENT = 25
# Sidecars have no SIGTERM handler, so a short grace keeps the total shutdown
# (scheduler child plus both sidecars) inside the LaunchAgent ExitTimeOut.
SIDECAR_TERMINATE_GRACE_SECONDS = 3.0
# launchd restarts this agent on its ThrottleInterval, so an unhandled fault
# would otherwise page and respawn every 30 seconds until an operator notices.
UNHANDLED_ERROR_BACKOFF_SECONDS = 900.0
#: Held for the supervisor's lifetime so an idle Mac does not take the whole
#: pipeline down with it. `-i` blocks idle system sleep, `-m` blocks disk sleep,
#: and `-w` ties the assertion to this process so it can never outlive us.
#: It cannot defeat a closed lid or a machine on battery, which is why the
#: heartbeat reports gaps as well: the assertion prevents what it can, and the
#: heartbeat makes the rest visible.
CAFFEINATE_BIN = Path("/usr/bin/caffeinate")
# Cycle outcomes the scheduler already reports to Telegram from inside its own
# run. Every other non-zero exit (a bad .env, a bad flag, a held run lock, a
# crash before its notifier exists) would otherwise fail silently, hourly.
SCHEDULER_SELF_REPORTED_EXITS = frozenset(
    {
        EXIT_PIPELINE_NO_SUITABLE_VIDEO,
        EXIT_PIPELINE_ERROR,
        EXIT_BUDGET_EXHAUSTED,
        EXIT_TIMEOUT,
    }
)

NotifyHook = Callable[[str, str], None]
CommandRunner = Callable[[Sequence[str], float, float], int]


@dataclass(frozen=True)
class SupervisorConfig:
    """Validated runtime configuration for unattended orchestration."""

    once: bool
    dry_run: bool
    interval_seconds: float
    jitter_seconds: float
    pipeline_timeout_seconds: float
    approval_timeout_seconds: float
    terminate_grace_seconds: float
    lock_path: Path
    scheduler_lock_path: Path
    pipeline_args: tuple[str, ...]
    feedback_worker_enabled: bool = True
    performance_worker_enabled: bool = False
    performance_timeout_seconds: float = 120.0
    candidate_queue_enabled: bool = False
    source_registry_enabled: bool = False
    source_health_timeout_seconds: float = 300.0
    source_prospect_refresh_enabled: bool = False
    source_prospect_timeout_seconds: float = 600.0
    youtube_oauth_health_enabled: bool = False
    youtube_oauth_health_timeout_seconds: float = 120.0
    tiktok_handoff_status_enabled: bool = False
    tiktok_handoff_timeout_seconds: float = 120.0
    operations_dashboard_enabled: bool = False
    operations_dashboard_port: int = 8787
    competitor_capture_enabled: bool = False
    competitor_timeout_seconds: float = 900.0
    #: The supervisor cycles every fifteen minutes and the niche does not, so
    #: the capture is handed a freshness guard rather than a schedule of its own.
    competitor_max_age_hours: float = 24.0
    no_candidate_backoff_enabled: bool = True
    no_candidate_max_backoff_seconds: float = 2 * 60 * 60


@dataclass
class ManagedWorker:
    """A long-running child and its private output file descriptor."""

    process: subprocess.Popen[Any]
    log_handle: Any
    restarts: int = 0
    # Why the predecessor of this child could not take ownership, if known.
    blocked_reason: str | None = None

    def stop(self, terminate_grace_seconds: float) -> None:
        """Stop the worker and always close the supervisor-owned log handle."""

        try:
            if self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=terminate_grace_seconds)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()
        finally:
            self.log_handle.close()


@dataclass(frozen=True)
class CycleCommands:
    """Fixed commands and identifiers for one unique supervised graph thread."""

    thread_id: str
    scheduler: tuple[str, ...]
    approval: tuple[str, ...]
    performance: tuple[str, ...] | None = None
    queue_dispatch: tuple[str, ...] | None = None
    source_health: tuple[str, ...] | None = None
    source_prospects: tuple[str, ...] | None = None
    oauth_health: tuple[str, ...] | None = None
    tiktok_handoff: tuple[str, ...] | None = None
    competitor: tuple[str, ...] | None = None


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Run budgeted discovery and automatically launch the Telegram approval "
            "worker for each paused LangGraph thread. Pipeline arguments follow --."
        )
    )
    parser.add_argument("--once", action="store_true", help="Run one cycle and exit.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the fixed child commands without starting either process.",
    )
    parser.add_argument("--interval", type=float, default=3600, metavar="SECONDS")
    parser.add_argument("--jitter", type=float, default=300, metavar="SECONDS")
    parser.add_argument(
        "--pipeline-timeout", type=float, default=1800, metavar="SECONDS"
    )
    parser.add_argument(
        "--approval-timeout",
        type=float,
        default=None,
        metavar="SECONDS",
        help="Supervisor timeout for Telegram review; defaults above the configured callback timeout.",
    )
    parser.add_argument(
        "--terminate-grace", type=float, default=10, metavar="SECONDS"
    )
    parser.add_argument("--lock-path", type=Path, default=DEFAULT_SUPERVISOR_LOCK)
    parser.add_argument(
        "--scheduler-lock-path", type=Path, default=DEFAULT_SCHEDULER_LOCK
    )
    parser.add_argument(
        "--ping-slug",
        default=None,
        metavar="SLUG",
        help=(
            "Check name this agent beats to on the external uptime monitor. "
            "The tokenised base URL stays in .env; only this slug is safe to "
            "write into a LaunchAgent plist."
        ),
    )
    parser.add_argument(
        "--no-feedback-worker",
        action="store_true",
        help="Do not manage the continuous Telegram feedback listener.",
    )
    parser.add_argument(
        "--no-operations-dashboard",
        action="store_true",
        help="Do not manage the shared loopback operations dashboard.",
    )
    parser.add_argument("pipeline_args", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    if args.interval <= 0:
        parser.error("--interval must be positive")
    if args.jitter < 0:
        parser.error("--jitter must be non-negative")
    if args.pipeline_timeout <= 0 or args.terminate_grace <= 0:
        parser.error("--pipeline-timeout and --terminate-grace must be positive")
    if args.approval_timeout is not None and args.approval_timeout <= 0:
        parser.error("--approval-timeout must be positive")
    args.pipeline_args = _normalize_pipeline_args(args.pipeline_args)
    return args


def build_cycle_commands(
    config: SupervisorConfig,
    *,
    thread_id: str | None = None,
) -> CycleCommands:
    """Build fixed, shell-free commands for one unique graph thread."""

    from run_pipeline import parse_args as parse_pipeline_args

    parsed = parse_pipeline_args(config.pipeline_args)
    if parsed.thread_id:
        raise ValueError(
            "supervisor pipeline arguments must not set --thread-id; each cycle "
            "receives a unique identifier"
        )
    cycle_thread_id = thread_id or uuid4().hex
    checkpoint_path = _canonical_file_request(Path(parsed.checkpoint_db))
    runs_dir = _project_path(Path(parsed.runs_dir)).expanduser().resolve()
    # Re-assert canonical artifact paths at the end of argv. argparse uses the
    # last scalar value, so both children are guaranteed to address the exact
    # same storage even on macOS (/tmp -> /private/tmp, /var -> /private/var).
    pipeline_args = (
        *config.pipeline_args,
        "--runs-dir",
        str(runs_dir),
        "--checkpoint-db",
        str(checkpoint_path),
        "--thread-id",
        cycle_thread_id,
    )
    scheduler_command = (
        sys.executable,
        str(SCHEDULER_SCRIPT),
        "--once",
        "--timeout",
        str(config.pipeline_timeout_seconds),
        "--terminate-grace",
        str(config.terminate_grace_seconds),
        "--lock-path",
        str(config.scheduler_lock_path),
        "--",
        *pipeline_args,
    )

    approval_command = (
        sys.executable,
        str(APPROVAL_WORKER_SCRIPT),
        "--thread-id",
        cycle_thread_id,
        "--checkpoint-db",
        str(checkpoint_path),
        "--runs-dir",
        str(runs_dir),
        "--if-pending",
    )
    performance_command = (
        (
            sys.executable,
            str(PERFORMANCE_WORKER_SCRIPT),
            "--once",
            "--no-alert",
        )
        if config.performance_worker_enabled
        else None
    )
    destination = (
        "youtube_shorts"
        if parsed.route == "tiktok_to_youtube"
        else "tiktok"
    )
    queue_dispatch_command = (
        (
            sys.executable,
            str(PUBLISH_QUEUE_WORKER_SCRIPT),
            "--destination",
            destination,
            "--runs-dir",
            str(runs_dir),
            "--timeout",
            str(config.pipeline_timeout_seconds),
            "--terminate-grace",
            str(config.terminate_grace_seconds),
        )
        if config.candidate_queue_enabled
        else None
    )
    source_health_command = (
        (
            sys.executable,
            str(SOURCE_HEALTH_WORKER_SCRIPT),
            "--source",
            "tiktok",
            "--destination",
            "youtube_shorts",
            "--runs-dir",
            str(runs_dir),
            "--accounts",
            *parsed.accounts,
        )
        if (
            config.source_registry_enabled
            and parsed.route == "tiktok_to_youtube"
            and parsed.accounts
        )
        else None
    )
    source_prospect_command = (
        (
            sys.executable,
            str(SOURCE_PROSPECT_WORKER_SCRIPT),
            "--runs-dir",
            str(runs_dir),
        )
        if (
            config.source_registry_enabled
            and config.source_prospect_refresh_enabled
            and parsed.route == "tiktok_to_youtube"
        )
        else None
    )
    oauth_health_command = (
        (
            sys.executable,
            str(YOUTUBE_OAUTH_HEALTH_WORKER_SCRIPT),
            "--runs-dir",
            str(runs_dir),
        )
        if (
            config.youtube_oauth_health_enabled
            and parsed.route == "tiktok_to_youtube"
        )
        else None
    )
    tiktok_handoff_command = (
        (
            sys.executable,
            str(TIKTOK_HANDOFF_WORKER_SCRIPT),
            "--runs-dir",
            str(runs_dir),
        )
        if (
            config.tiktok_handoff_status_enabled
            and parsed.route == "youtube_to_tiktok"
        )
        else None
    )
    competitor_command = (
        (
            sys.executable,
            str(COMPETITOR_WORKER_SCRIPT),
            "--max-age-hours",
            str(config.competitor_max_age_hours),
        )
        if config.competitor_capture_enabled
        else None
    )
    return CycleCommands(
        thread_id=cycle_thread_id,
        scheduler=scheduler_command,
        approval=approval_command,
        performance=performance_command,
        queue_dispatch=queue_dispatch_command,
        source_health=source_health_command,
        source_prospects=source_prospect_command,
        oauth_health=oauth_health_command,
        tiktok_handoff=tiktok_handoff_command,
        competitor=competitor_command,
    )


def run_supervised_cycle(
    config: SupervisorConfig,
    *,
    run: CommandRunner | None = None,
    notify: NotifyHook | None = None,
    thread_id: str | None = None,
) -> int:
    """Run discovery and, only on success, process its pending human approval."""

    commands = build_cycle_commands(config, thread_id=thread_id)
    if config.dry_run:
        print(
            json.dumps(
                {
                    "dry_run": True,
                    "thread_id": commands.thread_id,
                    "scheduler_command": shlex.join(commands.scheduler),
                    "approval_command": shlex.join(commands.approval),
                    "performance_command": (
                        shlex.join(commands.performance)
                        if commands.performance is not None
                        else None
                    ),
                    "queue_dispatch_command": (
                        shlex.join(commands.queue_dispatch)
                        if commands.queue_dispatch is not None
                        else None
                    ),
                    "source_health_command": (
                        shlex.join(commands.source_health)
                        if commands.source_health is not None
                        else None
                    ),
                    "source_prospect_command": (
                        shlex.join(commands.source_prospects)
                        if commands.source_prospects is not None
                        else None
                    ),
                    "oauth_health_command": (
                        shlex.join(commands.oauth_health)
                        if commands.oauth_health is not None
                        else None
                    ),
                    "tiktok_handoff_command": (
                        shlex.join(commands.tiktok_handoff)
                        if commands.tiktok_handoff is not None
                        else None
                    ),
                },
                sort_keys=True,
            )
        )
        return 0

    runner = run or _default_runner
    if commands.tiktok_handoff is not None:
        handoff_result = runner(
            commands.tiktok_handoff,
            config.tiktok_handoff_timeout_seconds,
            config.terminate_grace_seconds,
        )
        if handoff_result != 0:
            _notify(
                notify,
                "error",
                "TikTok Inbox status refresh failed; pending handoffs remain "
                "in the ledger and will be retried next cycle.",
            )
    if commands.oauth_health is not None:
        oauth_health_result = runner(
            commands.oauth_health,
            config.youtube_oauth_health_timeout_seconds,
            config.terminate_grace_seconds,
        )
        if oauth_health_result in {
            EXIT_OAUTH_UNHEALTHY_ALERT,
            EXIT_OAUTH_UNHEALTHY_SILENT,
        }:
            if oauth_health_result == EXIT_OAUTH_UNHEALTHY_ALERT:
                _notify(
                    notify,
                    "error",
                    "YouTube OAuth health is not ready. Discovery and queued "
                    "publication were paused before any paid or external side effect.",
                )
            return EXIT_PIPELINE_ERROR
        if oauth_health_result != 0:
            _notify(
                notify,
                "error",
                "YouTube OAuth health check failed unexpectedly; this cycle was "
                "stopped before discovery.",
            )
            return oauth_health_result
    # Publication of already-approved candidates depends on the OAuth gate above
    # and on nothing else: a source-discovery outage must not withhold work a
    # reviewer already approved.
    if commands.queue_dispatch is not None:
        queue_result = runner(
            commands.queue_dispatch,
            config.pipeline_timeout_seconds + config.terminate_grace_seconds + 30,
            config.terminate_grace_seconds,
        )
        if queue_result != 0:
            _notify(
                notify,
                "error",
                "Approved candidate publication failed; the queue ledger retained "
                "the terminal result for review.",
            )
    if commands.source_prospects is not None:
        prospect_result = runner(
            commands.source_prospects,
            config.source_prospect_timeout_seconds,
            config.terminate_grace_seconds,
        )
        if prospect_result != 0:
            _notify(
                notify,
                "error",
                "Source prospect refresh failed; existing rights-cleared sources "
                "will continue through the normal health and discovery cycle.",
            )
    if commands.source_health is not None:
        source_health_result = runner(
            commands.source_health,
            config.source_health_timeout_seconds,
            config.terminate_grace_seconds,
        )
        if source_health_result == EXIT_NO_ACTIVE_SOURCES:
            _notify(
                notify,
                "no_suitable_video",
                "No rights-cleared TikTok source profile is currently healthy; "
                "the registry will retry quarantined profiles automatically.",
            )
            # Not EXIT_PIPELINE_NO_SUITABLE_VIDEO: a source-registry outage is not
            # content exhaustion and must not trigger the no-candidate backoff.
            return EXIT_NO_ACTIVE_SOURCES
        if source_health_result != 0:
            _notify(
                notify,
                "error",
                "Source health refresh failed; discovery was skipped to preserve "
                "the rights-cleared source boundary.",
            )
            return source_health_result
    if commands.performance is not None:
        performance_result = runner(
            commands.performance,
            config.performance_timeout_seconds,
            config.terminate_grace_seconds,
        )
        if performance_result != 0:
            _notify(
                notify,
                "error",
                "YouTube performance collection failed; the publishing cycle "
                "will continue without learned metrics.",
            )
    if commands.competitor is not None:
        # Cheap on most cycles: the worker's own freshness guard turns this into
        # a no-op until the ledger ages out. Placed here rather than after
        # approval because the common path returns early when nothing is pending.
        competitor_result = runner(
            commands.competitor,
            config.competitor_timeout_seconds,
            config.terminate_grace_seconds,
        )
        if competitor_result != 0:
            # Deliberately not an alert. Niche research is context for a weekly
            # read, not a gate on publishing, and paging for it would train the
            # operator to ignore the channel that also carries real failures.
            print(
                json.dumps(
                    {"competitor_capture": "failed", "exit_code": competitor_result},
                    sort_keys=True,
                ),
                file=sys.stderr,
            )
    scheduler_result = runner(
        commands.scheduler,
        config.pipeline_timeout_seconds + config.terminate_grace_seconds + 30,
        config.terminate_grace_seconds,
    )
    if scheduler_result != 0:
        if scheduler_result not in SCHEDULER_SELF_REPORTED_EXITS:
            _notify(
                notify,
                "error",
                "Discovery did not run this cycle: the scheduler exited with "
                f"code {scheduler_result}. Every following cycle fails the same "
                "way until the cause is fixed.",
            )
        return scheduler_result

    approval_result = runner(
        commands.approval,
        config.approval_timeout_seconds,
        config.terminate_grace_seconds,
    )
    if approval_result == EXIT_NO_PENDING_APPROVAL:
        print(
            json.dumps(
                {
                    "thread_id": commands.thread_id,
                    "supervisor": "no_pending_approval",
                },
                sort_keys=True,
            )
        )
        return 0
    if approval_result != 0:
        _notify(
            notify,
            "error",
            _approval_failure_message(commands.thread_id, approval_result),
        )
    return approval_result


# A render is the slow part of a revision round, and the pipeline already allows
# itself half an hour for one.
_REVISION_RENDER_ALLOWANCE_SECONDS = 1800.0


def _minimum_approval_timeout(settings: Any, *, revision_max_rounds: int) -> float:
    """Patience for every decision the reviewer may be asked for, plus the renders.

    Sized for a single decision, this window expires part-way through a revision
    and strands the thread: the supervisor gives each cycle a fresh thread id, so
    nothing ever returns to the one left waiting.

    Derived from ``revision_max_rounds`` rather than set alongside it, so raising
    the cap cannot quietly leave the window behind.
    """

    per_decision = (
        settings.telegram_approval_timeout_seconds
        + settings.telegram_poll_timeout_seconds
        + settings.request_timeout_seconds
        + 30
    )
    return (
        per_decision * (revision_max_rounds + 1)
        + _REVISION_RENDER_ALLOWANCE_SECONDS * revision_max_rounds
    )


def _record_publisher_host(path: Path) -> None:
    """Claim a missing publisher-host record, or report why this host may not publish.

    Never stops the supervisor: preflight and the publish node enforce the
    guard on every cycle, so this only makes the reason visible at startup.
    """

    from services.publisher_host import PublisherHostError, record_host_at_start

    try:
        warning = record_host_at_start(path)
    except (OSError, PublisherHostError) as exc:
        warning = f"publisher-host guard: could not record this host ({exc.__class__.__name__})"
    if warning is not None:
        print(warning, file=sys.stderr)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    signal.signal(signal.SIGTERM, _raise_keyboard_interrupt)

    from config import get_settings

    try:
        settings = get_settings()
    except Exception as exc:  # noqa: BLE001 - a bad .env must not become a restart loop
        # Only the exception type is logged: pydantic echoes the rejected input
        # value, which for a mistyped credential would land in this log file.
        # `run_pipeline.py --preflight-only` reproduces the detail interactively.
        print(
            f"supervisor configuration is invalid ({exc.__class__.__name__}); "
            "re-run run_pipeline.py --preflight-only to see the rejected field",
            file=sys.stderr,
        )
        return 2
    minimum_approval_timeout = _minimum_approval_timeout(
        settings, revision_max_rounds=settings.revision_max_rounds
    )
    approval_timeout = args.approval_timeout or minimum_approval_timeout
    if (
        not settings.use_mock_telegram
        and approval_timeout < minimum_approval_timeout
    ):
        print(
            "--approval-timeout must exceed the configured Telegram callback window",
            file=sys.stderr,
        )
        return 2

    config = SupervisorConfig(
        once=args.once,
        dry_run=args.dry_run,
        interval_seconds=args.interval,
        jitter_seconds=args.jitter,
        pipeline_timeout_seconds=args.pipeline_timeout,
        approval_timeout_seconds=approval_timeout,
        terminate_grace_seconds=args.terminate_grace,
        lock_path=_project_path(args.lock_path),
        scheduler_lock_path=_project_path(args.scheduler_lock_path),
        pipeline_args=tuple(args.pipeline_args),
        feedback_worker_enabled=not args.no_feedback_worker and not settings.use_mock_telegram,
        performance_worker_enabled=settings.youtube_performance_enabled,
        performance_timeout_seconds=max(
            120.0,
            settings.request_timeout_seconds
            * settings.youtube_performance_max_items_per_poll,
        ),
        candidate_queue_enabled=settings.candidate_queue_enabled,
        source_registry_enabled=settings.source_registry_enabled,
        source_health_timeout_seconds=max(
            120.0,
            (settings.tiktok_local_discovery_timeout_seconds * 3) + 30,
        ),
        source_prospect_refresh_enabled=(
            settings.source_registry_enabled
            and settings.source_prospect_refresh_enabled
        ),
        source_prospect_timeout_seconds=max(
            300.0,
            settings.tiktok_local_discovery_timeout_seconds * 6,
        ),
        youtube_oauth_health_enabled=(
            settings.youtube_oauth_health_enabled
            and not settings.use_mock_publisher
        ),
        youtube_oauth_health_timeout_seconds=max(
            60.0,
            settings.request_timeout_seconds * 3,
        ),
        tiktok_handoff_status_enabled=(
            settings.tiktok_publish_enabled
            and settings.tiktok_draft_route_enabled
            and not settings.use_mock_publisher
        ),
        tiktok_handoff_timeout_seconds=max(
            60.0,
            settings.request_timeout_seconds * 3,
        ),
        operations_dashboard_enabled=(
            settings.operations_dashboard_enabled
            and not args.no_operations_dashboard
        ),
        operations_dashboard_port=settings.operations_dashboard_port,
        no_candidate_backoff_enabled=(
            settings.supervisor_no_candidate_backoff_enabled
        ),
        no_candidate_max_backoff_seconds=(
            settings.supervisor_no_candidate_max_backoff_seconds
        ),
        # Both halves are required: the capture with no channels configured is a
        # worker that starts, finds nothing to read, and exits non-zero once a
        # cycle forever.
        competitor_capture_enabled=(
            settings.competitor_intelligence_enabled
            and bool(settings.competitor_intelligence_channels)
        ),
        competitor_timeout_seconds=float(
            settings.competitor_intelligence_timeout_seconds
        ),
    )
    notify = default_notifier(settings)

    try:
        build_cycle_commands(config, thread_id="configuration-check")
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        _notify(
            notify,
            "error",
            f"Supervisor arguments are invalid, so no cycle can run: {exc}",
        )
        return 2

    feedback_worker: ManagedWorker | None = None
    operations_worker: ManagedWorker | None = None
    consecutive_no_candidate_cycles = 0
    previous_no_candidate_reason: str | None = None
    heartbeat = SupervisorHeartbeat(
        DEFAULT_SUPERVISOR_LOCK.parent,
        interval_seconds=config.interval_seconds,
    )
    # The heartbeat reports an outage once cycling resumes; this reports life
    # while it is still happening, so a machine that never comes back is noticed
    # by someone other than this machine.
    uptime_ping = UptimePing(
        (
            settings.uptime_ping_base_url.get_secret_value()
            if settings.uptime_ping_base_url is not None and not config.dry_run
            else None
        ),
        args.ping_slug or DEFAULT_PING_SLUG,
    )
    sleep_assertion = hold_sleep_assertion()
    try:
        with single_instance_lock(config.lock_path):
            if not config.dry_run and not settings.use_mock_publisher:
                _record_publisher_host(settings.publisher_host_record_path)
            if should_start_feedback_worker(config):
                feedback_worker = start_feedback_worker(DEFAULT_FEEDBACK_LOG)
            if should_start_operations_dashboard(config):
                operations_worker = start_operations_dashboard(
                    DEFAULT_OPERATIONS_LOG,
                    port=config.operations_dashboard_port,
                )
            while True:
                if should_start_feedback_worker(config):
                    feedback_worker = ensure_feedback_worker(
                        feedback_worker,
                        log_path=DEFAULT_FEEDBACK_LOG,
                        terminate_grace_seconds=config.terminate_grace_seconds,
                        notify=notify,
                    )
                if should_start_operations_dashboard(config):
                    operations_worker = ensure_operations_dashboard(
                        operations_worker,
                        log_path=DEFAULT_OPERATIONS_LOG,
                        port=config.operations_dashboard_port,
                        terminate_grace_seconds=config.terminate_grace_seconds,
                    )
                # Observed before the cycle runs: the gap that matters is the
                # one since the last cycle started, and a long cycle must not
                # be able to disguise itself as an outage.
                heartbeat_outcome = _report_heartbeat(heartbeat, notify=notify)
                _beat_uptime(uptime_ping)
                result = run_supervised_cycle(config, notify=notify)
                heartbeat.record_cycle_outcome(
                    result,
                    catch_up=bool(
                        heartbeat_outcome and heartbeat_outcome.catch_up_due
                    ),
                )
                _complete_uptime(
                    uptime_ping,
                    route_ready=route_exit_is_ready(result),
                )
                if config.once or config.dry_run:
                    return result
                current_no_candidate_reason = None
                current_failure_code = None
                if result == EXIT_PIPELINE_NO_SUITABLE_VIDEO:
                    reasons = latest_discovery_failure_reasons(
                        settings,
                        runs_dir=settings.audit_runs_dir,
                    )
                    current_no_candidate_reason = reasons[0] if reasons else "unknown"
                elif result == EXIT_PIPELINE_ERROR:
                    current_failure_code = latest_pipeline_failure_code(
                        settings,
                        runs_dir=settings.audit_runs_dir,
                    )
                consecutive_no_candidate_cycles = _next_no_candidate_streak(
                    consecutive_no_candidate_cycles,
                    result,
                    previous_reason=previous_no_candidate_reason,
                    current_reason=current_no_candidate_reason,
                )
                previous_no_candidate_reason = current_no_candidate_reason
                tournament_activity = tournament_activity_is_high(
                    settings,
                    now=datetime.now(timezone.utc),
                )
                delay = _next_cycle_delay(
                    config,
                    consecutive_no_candidate_cycles=(
                        consecutive_no_candidate_cycles
                    ),
                    tournament_activity_high=tournament_activity,
                    failure_code=current_failure_code,
                )
                print(
                    json.dumps(
                        {
                            "supervisor_exit_code": result,
                            "next_cycle_seconds": delay,
                            "consecutive_no_candidate_cycles": (
                                consecutive_no_candidate_cycles
                            ),
                            "no_candidate_reason": current_no_candidate_reason,
                            "failure_code": current_failure_code,
                            "tournament_activity_high": tournament_activity,
                        },
                        sort_keys=True,
                    )
                )
                _expect_next_cycle(heartbeat, delay)
                time.sleep(delay)
    except AlreadyRunningError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_ALREADY_RUNNING
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # noqa: BLE001 - launchd would restart this silently
        traceback.print_exc()
        _notify(
            notify,
            "error",
            "The supervisor stopped on an unhandled "
            f"{exc.__class__.__name__}; it will pause "
            f"{int(UNHANDLED_ERROR_BACKOFF_SECONDS // 60)} minutes before "
            "launchd restarts it, and repeat until the cause is fixed.",
        )
        # Release the sidecars first: launchd may only wait ExitTimeOut for this
        # process, and orphaned children would outlive the backoff.
        _stop_sidecars(feedback_worker, operations_worker, config)
        feedback_worker = None
        operations_worker = None
        _backoff_after_unhandled_error()
        return EXIT_SUPERVISOR_ERROR
    finally:
        _stop_sidecars(feedback_worker, operations_worker, config)
        _release_sleep_assertion(sleep_assertion)


def _release_sleep_assertion(process: subprocess.Popen[Any] | None) -> None:
    """Drop the power assertion promptly rather than waiting on -w to notice."""

    if process is None or process.poll() is not None:
        return
    try:
        process.terminate()
    except OSError:
        pass


def _stop_sidecars(
    feedback_worker: ManagedWorker | None,
    operations_worker: ManagedWorker | None,
    config: SupervisorConfig,
) -> None:
    """Stop every managed sidecar within the bounded shutdown budget."""

    sidecar_grace = _sidecar_grace_seconds(config.terminate_grace_seconds)
    if feedback_worker is not None:
        feedback_worker.stop(sidecar_grace)
    if operations_worker is not None:
        operations_worker.stop(sidecar_grace)


def _backoff_after_unhandled_error(
    seconds: float = UNHANDLED_ERROR_BACKOFF_SECONDS,
) -> None:
    """Slow a crash loop without leaving a sidecar or a lock behind."""

    try:
        time.sleep(seconds)
    except KeyboardInterrupt:
        # A LaunchAgent stop during the backoff is a clean stop, not a crash.
        pass


def _next_no_candidate_streak(
    previous: int,
    result: int,
    *,
    previous_reason: str | None = None,
    current_reason: str | None = None,
) -> int:
    """Track repeated unchanged quality exhaustion, resetting on a new reason."""

    if previous < 0:
        raise ValueError("no-candidate streak cannot be negative")
    if result == EXIT_PIPELINE_NO_SUITABLE_VIDEO:
        if previous_reason and current_reason and previous_reason != current_reason:
            return 1
        return previous + 1
    return 0


def _raise_keyboard_interrupt(_signum: int, _frame: object) -> None:
    """Route LaunchAgent termination through the managed-worker cleanup block."""

    raise KeyboardInterrupt


def _next_cycle_delay(
    config: SupervisorConfig,
    *,
    consecutive_no_candidate_cycles: int,
    jitter: float | None = None,
    tournament_activity_high: bool = False,
    failure_code: str | None = None,
) -> float:
    """Return a bounded exponential delay for repeated unchanged exhaustion."""

    if consecutive_no_candidate_cycles < 0:
        raise ValueError("no-candidate streak cannot be negative")
    base_delay = config.interval_seconds
    if (
        config.no_candidate_backoff_enabled
        and consecutive_no_candidate_cycles > 0
    ):
        exponent = min(consecutive_no_candidate_cycles - 1, 16)
        base_delay = min(
            config.interval_seconds * (2**exponent),
            max(
                config.interval_seconds,
                config.no_candidate_max_backoff_seconds,
            ),
        )
    # During a verified event window, new source posts arrive frequently enough
    # that the normal cadence is worth restoring. Outside it, unchanged drought
    # reasons keep the exponential backoff above.
    if tournament_activity_high:
        base_delay = min(base_delay, config.interval_seconds)
    if failure_code is not None:
        base_delay = scheduler_retry_delay(
            failure_code,
            base_seconds=config.interval_seconds,
            maximum_seconds=max(
                config.interval_seconds,
                config.no_candidate_max_backoff_seconds,
            ),
        )
    jitter_value = (
        random.uniform(-config.jitter_seconds, config.jitter_seconds)
        if jitter is None
        else jitter
    )
    if not -config.jitter_seconds <= jitter_value <= config.jitter_seconds:
        raise ValueError("supervisor jitter is outside its configured bounds")
    return max(1.0, base_delay + jitter_value)


def _default_runner(
    command: Sequence[str],
    timeout_seconds: float,
    terminate_grace_seconds: float,
) -> int:
    return run_subprocess(
        command,
        timeout_seconds=timeout_seconds,
        terminate_grace_seconds=terminate_grace_seconds,
    )


def _approval_failure_message(thread_id: str, return_code: int) -> str:
    if return_code == EXIT_TIMEOUT:
        return f"Approval timed out for pipeline thread {thread_id}."
    return (
        f"Approval worker failed for pipeline thread {thread_id} "
        f"with exit code {return_code}."
    )


def _notify(
    notify: NotifyHook | None,
    kind: str,
    message: str,
) -> None:
    if notify is None:
        return
    try:
        notify(kind, message)
    except Exception as exc:  # noqa: BLE001 - operational alerts are best effort
        print(
            f"supervisor notification failed: {exc.__class__.__name__}",
            file=sys.stderr,
        )


def _normalize_pipeline_args(arguments: Sequence[str]) -> list[str]:
    normalized = list(arguments)
    if normalized[:1] == ["--"]:
        normalized = normalized[1:]
    return normalized or list(DEFAULT_PIPELINE_ARGS)


def _project_path(path: Path) -> Path:
    return path if path.is_absolute() else PROJECT_DIR / path


def _canonical_file_request(path: Path) -> Path:
    """Canonicalize a trusted parent without following the requested file leaf."""

    absolute = _project_path(path.expanduser())
    return absolute.parent.resolve() / absolute.name


def should_start_feedback_worker(config: SupervisorConfig) -> bool:
    """Return whether this supervisor instance should own the feedback listener."""

    return config.feedback_worker_enabled and not config.once and not config.dry_run


def _report_heartbeat(
    heartbeat: SupervisorHeartbeat,
    *,
    notify: NotifyHook,
) -> HeartbeatOutcome | None:
    """Send the liveness message this cycle revealed, if there is one."""

    try:
        outcome = heartbeat.observe_cycle()
    except Exception:  # noqa: BLE001 - liveness reporting never stops a cycle
        return None
    message = outcome.message
    if message:
        _notify(notify, outcome.level, message)
    return outcome


def _expect_next_cycle(heartbeat: SupervisorHeartbeat, delay: float) -> None:
    """Tell the heartbeat when the next cycle is due, so a planned wait is not
    later reported as an outage."""

    try:
        heartbeat.expect_next_cycle(delay)
    except Exception:  # noqa: BLE001 - liveness reporting never stops a cycle
        return


def _beat_uptime(ping: Any) -> None:
    """Report a cycle start outward. Nothing about the monitor may stop it."""

    try:
        start = getattr(ping, "start", None)
        if callable(start):
            start()
        else:
            ping.beat()
    except Exception:  # noqa: BLE001 - liveness reporting never stops a cycle
        return


def _complete_uptime(ping: Any, *, route_ready: bool) -> None:
    """Separate route failure from a dead supervisor on the existing monitor."""

    try:
        if route_ready:
            ping.beat()
        else:
            fail = getattr(ping, "fail", None)
            if callable(fail):
                fail()
            else:
                ping.beat()
    except Exception:  # noqa: BLE001 - reporting never changes the cycle result
        return


def hold_sleep_assertion() -> subprocess.Popen[Any] | None:
    """Ask macOS not to idle-sleep while the supervisor is alive.

    Returns None wherever caffeinate does not exist, because a missing power
    assertion is a weaker guarantee, not a reason to stop orchestrating. The
    assertion is tied to this pid, so it is released whether we exit cleanly or
    are killed.

    This does not cover a closed lid or a machine running on battery, and on
    9-11 August 2026 that Mac slept for 39 unbroken hours on battery. The
    heartbeat exists because this alone is not enough.
    """

    if not CAFFEINATE_BIN.is_file():
        return None
    try:
        return subprocess.Popen(
            [str(CAFFEINATE_BIN), "-i", "-m", "-w", str(os.getpid())],
            cwd=PROJECT_DIR,
            env=sanitized_environment(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            shell=False,
        )
    except OSError:
        return None


def start_feedback_worker(log_path: Path) -> ManagedWorker:
    """Start the Telegram feedback listener with a shell-free, allowlisted environment."""

    resolved_log_path = _project_path(log_path).expanduser().resolve()
    resolved_log_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(resolved_log_path.parent, 0o700)
    flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(resolved_log_path, flags | nofollow, 0o600)
    log_handle = os.fdopen(fd, "ab", buffering=0)
    os.chmod(resolved_log_path, 0o600)
    try:
        process = subprocess.Popen(
            [
                sys.executable,
                str(FEEDBACK_WORKER_SCRIPT),
                "--lock-path",
                str(DEFAULT_FEEDBACK_LOCK),
            ],
            cwd=PROJECT_DIR,
            env=sanitized_environment(),
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            shell=False,
        )
    except Exception:
        log_handle.close()
        raise
    print(
        json.dumps(
            {
                "feedback_worker": "started",
                "pid": process.pid,
                "log": str(resolved_log_path),
            },
            sort_keys=True,
        )
    )
    return ManagedWorker(process=process, log_handle=log_handle)


def ensure_feedback_worker(
    worker: ManagedWorker | None,
    *,
    log_path: Path,
    terminate_grace_seconds: float,
    notify: NotifyHook | None = None,
) -> ManagedWorker:
    """Keep one feedback listener alive, replacing a child that exited unexpectedly."""

    if worker is not None and worker.process.poll() is None:
        return worker
    restarts = 0
    blocked_reason: str | None = None
    if worker is not None:
        # Exit 73 means an unmanaged listener (typically an orphan of a
        # hard-killed supervisor) still holds the worker lock, so this
        # supervisor's replacement child cannot record any reviewer reply.
        if worker.process.poll() == EXIT_ALREADY_RUNNING:
            blocked_reason = "already_running_elsewhere"
        worker.stop(_sidecar_grace_seconds(terminate_grace_seconds))
        restarts = worker.restarts + 1
        print(
            json.dumps(
                {
                    "feedback_worker": blocked_reason or "restarting",
                    "restarts": restarts,
                },
                sort_keys=True,
            )
        )
        if blocked_reason is not None and worker.blocked_reason is None:
            # Alert on the transition only: the retry itself is once per cycle
            # and recovers on its own as soon as the orphan exits.
            _notify(
                notify,
                "error",
                "A Telegram feedback listener outside this supervisor holds the "
                "worker lock, so reviewer replies are not being recorded by this "
                "service.",
            )
    replacement = start_feedback_worker(log_path)
    replacement.restarts = restarts
    replacement.blocked_reason = blocked_reason
    return replacement


def _sidecar_grace_seconds(terminate_grace_seconds: float) -> float:
    """Bound sidecar shutdown so a full stop fits inside the LaunchAgent timeout."""

    return min(terminate_grace_seconds, SIDECAR_TERMINATE_GRACE_SECONDS)


def should_start_operations_dashboard(config: SupervisorConfig) -> bool:
    return (
        config.operations_dashboard_enabled
        and not config.once
        and not config.dry_run
    )


def start_operations_dashboard(log_path: Path, *, port: int) -> ManagedWorker:
    """Start the loopback-only read-only dashboard as a managed child."""

    resolved_log_path = _project_path(log_path).expanduser().resolve()
    resolved_log_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(resolved_log_path.parent, 0o700)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(
        resolved_log_path,
        os.O_APPEND | os.O_CREAT | os.O_WRONLY | nofollow,
        0o600,
    )
    log_handle = os.fdopen(fd, "ab", buffering=0)
    os.chmod(resolved_log_path, 0o600)
    try:
        process = subprocess.Popen(
            [
                sys.executable,
                str(OPERATIONS_SCRIPT),
                "serve",
                "--bind",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            cwd=PROJECT_DIR,
            env=sanitized_environment(),
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            shell=False,
        )
    except Exception:
        log_handle.close()
        raise
    print(
        json.dumps(
            {
                "operations_dashboard": "started",
                "port": port,
            },
            sort_keys=True,
        )
    )
    return ManagedWorker(process=process, log_handle=log_handle)


def ensure_operations_dashboard(
    worker: ManagedWorker | None,
    *,
    log_path: Path,
    port: int,
    terminate_grace_seconds: float,
) -> ManagedWorker:
    if worker is not None and worker.process.poll() is None:
        return worker
    restarts = 0
    if worker is not None:
        worker.stop(_sidecar_grace_seconds(terminate_grace_seconds))
        restarts = worker.restarts + 1
        print(
            json.dumps(
                {"operations_dashboard": "restarting", "restarts": restarts},
                sort_keys=True,
            )
        )
    replacement = start_operations_dashboard(log_path, port=port)
    replacement.restarts = restarts
    return replacement


if __name__ == "__main__":
    raise SystemExit(main())
