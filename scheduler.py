"""Budget-aware process scheduler for ``run_pipeline.py``."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import random
import shlex
import signal
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, time as datetime_time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence
from zoneinfo import ZoneInfo

from models import Platform
from services.api_spend import ApiSpendBlocked, ApiSpendUnavailable, ledger_from_settings
from services.run_budget import (
    BudgetAmounts,
    BudgetExceeded,
    DailyCeilings,
    RunBudget,
)
from services.resource_preflight import (
    MachineResources,
    read_machine_resources,
    saturation_reason,
)
from services.subprocess_security import sanitized_path


PROJECT_DIR = Path(__file__).resolve().parent
#: Where a failed discovery leaves its reasons for the notifier to read.
#: Defined here because run_pipeline already imports from this module.
DISCOVERY_REASONS_FILENAME = "last_discovery_reasons.json"
PIPELINE_SCRIPT = PROJECT_DIR / "run_pipeline.py"
# No default accounts. These were long-dead handles, and a default here is
# the same trap the LaunchAgent installer had: it silently aims discovery at
# profiles that return nothing, which reads as "no videos found" forever.
DEFAULT_PIPELINE_ARGS: tuple[str, ...] = ()
EXIT_BUDGET_EXHAUSTED = 75
EXIT_TIMEOUT = 124
# Safety margin so a child about to be killed is never treated as orphaned.
RESERVATION_TTL_MARGIN_SECONDS = 300.0
# Child (run_pipeline.py) terminal-outcome exit codes, mapped to notifications here.
EXIT_PIPELINE_NO_SUITABLE_VIDEO = 20
EXIT_PIPELINE_ERROR = 21

# (kind, human_message) -> None. Best-effort; must never raise into the scheduler.
NotifyHook = Callable[[str, str], None]
_BASE_ENV_KEYS = {
    # A path, not a secret: where systemd put the unit's decrypted credentials.
    # The strategist and optimizer run in a child process and need it to find
    # the Anthropic key; the key itself never travels in the environment.
    "CREDENTIALS_DIRECTORY",
    "HOME",
    "LANG",
    "LANGGRAPH_STRICT_MSGPACK",
    "LC_ALL",
    "LC_CTYPE",
    "NO_PROXY",
    "PATH",
    "SSL_CERT_DIR",
    "SSL_CERT_FILE",
    "TZ",
    "USER",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "HTTP_PROXY",
    "HTTPS_PROXY",
}
_DIRECT_LIVE_ENV_KEYS = {
    "TIKTOK_CLIENT_KEY",
    "TIKTOK_CLIENT_SECRET",
    "TIKTOK_OPEN_ID",
    "TIKTOK_REFRESH_EXPIRES_AT",
    "TIKTOK_REFRESH_EXPIRES_IN",
    "TIKTOK_REFRESH_TOKEN",
    "TIKTOK_SCOPES",
    "TIKTOK_TOKEN_EXPIRES_AT",
    "TIKTOK_TOKEN_EXPIRES_IN",
    "TIKTOK_TOKEN_TYPE",
    "TIKTOK_TOKEN_URL",
    "YOUTUBE_CLIENT_ID",
    "YOUTUBE_CLIENT_SECRET",
    "YOUTUBE_REFRESH_TOKEN",
    "YOUTUBE_SCOPES",
    "YOUTUBE_TOKEN_EXPIRES_AT",
    "YOUTUBE_TOKEN_EXPIRES_IN",
    "YOUTUBE_TOKEN_TYPE",
    "YOUTUBE_TOKEN_URL",
}
_FORBIDDEN_PIPELINE_FLAGS = {
    "--approve",
    "--approved",
    "--auto-approve",
    "--resume",
    "--resume-approved",
}


class AlreadyRunningError(RuntimeError):
    """Raised when another scheduler owns the process lock."""


@dataclass(frozen=True)
class SchedulerConfig:
    once: bool
    dry_run: bool
    interval_seconds: float
    jitter_seconds: float
    timeout_seconds: float
    terminate_grace_seconds: float
    lock_path: Path
    pipeline_args: tuple[str, ...]
    reservation: BudgetAmounts
    runs_per_day: int = 1
    max_posts_per_destination: int = 2
    post_destination: Platform = Platform.TIKTOK
    budget_db_path: Path = PROJECT_DIR / "runs" / "run_budget.sqlite"
    runs_dir: Path = PROJECT_DIR / "runs"
    posting_window_enabled: bool = False
    posting_timezone: str = "UTC"
    posting_timezone_after_transition: str | None = None
    posting_timezone_transition_at: datetime | None = None
    posting_window_start: datetime_time = datetime_time(hour=17)
    posting_window_end: datetime_time = datetime_time(hour=20)
    posting_windows_by_weekday: Mapping[
        int,
        tuple[datetime_time, datetime_time],
    ] = field(default_factory=dict)
    retry_until_post: bool = False
    candidate_queue_enabled: bool = False
    candidate_queue_target_depth: int = 2
    candidate_preparation_window_start: datetime_time = datetime_time(hour=9)
    #: Off here and on in Settings, deliberately. Reading the real machine is the
    #: point in production and poison in a test: the suite's own load reached 7.7
    #: per core and failed 26 unrelated cases, because ambient load was deciding
    #: their pre-gate. `main()` passes the Settings value, so production is
    #: guarded and anything building a config directly opts in on purpose.
    resource_preflight_enabled: bool = False
    #: A floor, not a scheduler. Both defaults are set where a cycle is hopeless
    #: rather than merely slow: a stricter gate on a 16 GB desktop would stop the
    #: pipeline for most of the operator's working day.
    resource_min_free_disk_gb: float = 8.0
    resource_max_load_per_core: float = 4.0
    #: Off here and on in Settings, for the same reason as the preflight flag
    #: above: `main()` passes the Settings value, so unplugged production
    #: pauses, while a config built directly opts in on purpose.
    pause_on_battery: bool = False
    #: Worst-case Claude API cost of one run, or None when the configured route
    #: makes no Claude calls. A run is only started when this much headroom is
    #: left in every Claude API limit, because the per-run ceiling is the most
    #: one run can spend.
    api_run_budget_usd: Decimal | None = None


@dataclass(frozen=True)
class PipelineInvocation:
    """Normalized child arguments that affect scheduling and budget gates."""

    pipeline_args: tuple[str, ...]
    discovery_targets: tuple[str, ...]
    source: Platform
    destination: Platform
    runs_dir: Path
    budget_db_path: Path
    # Last with a default so existing positional constructions keep working.
    backup_targets: tuple[str, ...] = ()


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Run the pipeline on a budgeted interval. Pipeline arguments follow --, "
            "for example: scheduler.py --once -- --accounts example_creator_b"
        )
    )
    parser.add_argument("--once", action="store_true", help="Run one cycle and exit.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and print one cycle without reserving budget or starting a child.",
    )
    parser.add_argument("--interval", type=float, default=3600, metavar="SECONDS")
    parser.add_argument("--jitter", type=float, default=300, metavar="SECONDS")
    parser.add_argument("--timeout", type=float, default=1800, metavar="SECONDS")
    parser.add_argument(
        "--terminate-grace", type=float, default=10, metavar="SECONDS"
    )
    parser.add_argument(
        "--lock-path", type=Path, default=Path("runs/scheduler.lock")
    )
    parser.add_argument(
        "--budget-db",
        type=Path,
        default=None,
        help="Optional assertion; must match CHILD --runs-dir/run_budget.sqlite.",
    )
    parser.add_argument(
        "--max-daily-scraper-usd",
        type=Decimal,
        default=None,
    )
    parser.add_argument(
        "--max-daily-scraper-runs",
        type=int,
        default=None,
    )
    parser.add_argument(
        "--max-daily-renders",
        type=int,
        default=None,
    )
    parser.add_argument(
        "--max-daily-publish-attempts",
        type=int,
        default=None,
    )
    parser.add_argument(
        "--reserve-scraper-usd",
        type=Decimal,
        default=None,
    )
    parser.add_argument("--reserve-scraper-runs", type=int, default=None)
    parser.add_argument("--reserve-renders", type=int, default=None)
    parser.add_argument(
        "--reserve-publish-attempts",
        type=int,
        default=None,
        help="Optional assertion; discovery always reserves zero publish attempts.",
    )
    parser.add_argument(
        "--runs-per-day",
        type=int,
        choices=(1, 2),
        default=None,
        help="Discovery cycles to run per UTC day (once or twice daily).",
    )
    parser.add_argument(
        "--max-posts-per-destination",
        type=int,
        default=None,
        help="Skip paid discovery once the destination already hit this many posts today (0 disables).",
    )
    parser.add_argument(
        "--post-destination",
        default=None,
        choices=[platform.value for platform in Platform],
        help="Destination platform whose daily post cap gates discovery.",
    )
    parser.add_argument("pipeline_args", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    _validate_numeric_args(parser, args)
    args.pipeline_args = _normalize_pipeline_args(args.pipeline_args)
    return args


def sanitized_environment(
    source: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build an allowlisted child environment without interpreter injection hooks."""

    source = os.environ if source is None else source
    application_keys = _application_environment_keys()
    environment = {
        key: value
        for key, value in source.items()
        if (key in _BASE_ENV_KEYS or key.upper() in application_keys)
        and not _is_anthropic_secret_name(key)
    }
    environment["PATH"] = sanitized_path(source.get("PATH", os.defpath))
    environment["LANGGRAPH_STRICT_MSGPACK"] = "true"
    return environment


def pipeline_command(pipeline_args: Sequence[str]) -> list[str]:
    """Return the fixed, shell-free pipeline command."""

    normalized = _normalize_pipeline_args(pipeline_args)
    return [sys.executable, str(PIPELINE_SCRIPT), *normalized]


def sleep_resistant_command(
    command: Sequence[str],
    *,
    platform: str | None = None,
    caffeinate_path: Path = Path("/usr/bin/caffeinate"),
) -> list[str]:
    """Prevent idle macOS sleep only while one paid pipeline child is active."""

    target_platform = sys.platform if platform is None else platform
    normalized = list(command)
    if (
        target_platform == "darwin"
        and caffeinate_path.is_file()
        and os.access(caffeinate_path, os.X_OK)
    ):
        return [str(caffeinate_path), "-i", *normalized]
    return normalized


def run_subprocess(
    command: Sequence[str],
    *,
    timeout_seconds: float,
    terminate_grace_seconds: float,
    environment: Mapping[str, str] | None = None,
) -> int:
    """Run one isolated child and clean up its process group on timeout or interrupt."""

    process = subprocess.Popen(
        sleep_resistant_command(command),
        cwd=PROJECT_DIR,
        env=dict(sanitized_environment() if environment is None else environment),
        stdin=subprocess.DEVNULL,
        start_new_session=True,
        shell=False,
    )
    try:
        return process.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        _stop_process_group(process, terminate_grace_seconds)
        return EXIT_TIMEOUT
    except KeyboardInterrupt:
        _stop_process_group(process, terminate_grace_seconds)
        raise


def run_cycle(config: SchedulerConfig, budget: RunBudget) -> int:
    """Launch the graph runner; the child authoritatively owns budget accounting."""

    command = pipeline_command(config.pipeline_args)
    if config.dry_run:
        budget.check(config.reservation)
        print(
            json.dumps(
                {
                    "dry_run": True,
                    "command": shlex.join(command),
                    "reservation": config.reservation.as_dict(),
                },
                sort_keys=True,
            )
        )
        return 0

    try:
        process = subprocess.Popen(
            sleep_resistant_command(command),
            cwd=PROJECT_DIR,
            env=sanitized_environment(),
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            shell=False,
        )
    except Exception:
        raise
    try:
        return process.wait(timeout=config.timeout_seconds)
    except subprocess.TimeoutExpired:
        _stop_process_group(process, config.terminate_grace_seconds)
        return EXIT_TIMEOUT
    except KeyboardInterrupt:
        _stop_process_group(process, config.terminate_grace_seconds)
        raise


@dataclass(frozen=True)
class CycleDecision:
    """Outcome of the free local pre-gate that runs before any paid cycle."""

    should_run: bool
    # ok | posting_window_closed | cadence_met | frequency_capped | budget_exhausted
    # | api_budget_exhausted
    reason: str
    alert: bool          # whether this warrants a Telegram operational alert
    message: str
    exit_code: int


def _effective_posting_timezone(
    config: SchedulerConfig,
    now: datetime,
) -> str:
    """Resolve a dated timezone migration without restarting the scheduler."""

    if now.tzinfo is None:
        raise ValueError("scheduler clock must be timezone-aware")
    transition_at = config.posting_timezone_transition_at
    after_transition = config.posting_timezone_after_transition
    if transition_at is None or after_transition is None:
        return config.posting_timezone
    if transition_at.tzinfo is None:
        raise ValueError("posting timezone transition must be timezone-aware")
    if now.astimezone(timezone.utc) >= transition_at.astimezone(timezone.utc):
        return after_transition
    return config.posting_timezone


def evaluate_cycle(
    config: SchedulerConfig,
    budget: RunBudget,
    *,
    posts_today: Callable[[Platform, datetime], int],
    now: datetime,
    queued_candidates: Callable[[Platform], int] | None = None,
    search_requested: bool = False,
    resources: Callable[[], MachineResources | None] | None = None,
    api_headroom: Callable[[], Decimal] | None = None,
) -> CycleDecision:
    """Decide, using only free local state, whether a paid discovery cycle may run.

    ``search_requested`` is an operator asking for a run through Telegram. It
    lifts the daily cadence, because "now rather than tomorrow" is precisely
    what was asked for. It lifts nothing else: the budget ceiling, the posting
    window and the per-destination cap bound what an unattended pipeline may
    spend and when it may post, and a chat message is not authorization to
    cross any of them.
    """

    if config.resource_preflight_enabled:
        read = resources or (
            lambda: read_machine_resources(config.runs_dir)
        )
        saturated = saturation_reason(
            read(),
            min_free_disk_gb=config.resource_min_free_disk_gb,
            max_load_per_core=config.resource_max_load_per_core,
            pause_on_battery=config.pause_on_battery,
        )
        if saturated is not None:
            # First, so a saturated box costs nothing: the expensive stages die
            # at the last step under load, twenty minutes after this point.
            return CycleDecision(
                False,
                "machine_saturated",
                False,
                f"Skipped the cycle because {saturated}. Nothing was discovered, "
                "rendered, or charged.",
                0,
            )

    posting_timezone = _effective_posting_timezone(config, now)
    local_now = now.astimezone(ZoneInfo(posting_timezone))
    if config.posting_window_enabled:
        posting_window_start, posting_window_end = (
            config.posting_windows_by_weekday.get(
                local_now.weekday(),
                (config.posting_window_start, config.posting_window_end),
            )
        )
        active_window_start = (
            config.candidate_preparation_window_start
            if config.candidate_queue_enabled
            else posting_window_start
        )
        if not _time_is_within_window(
            local_now.time(),
            start=active_window_start,
            end=posting_window_end,
        ):
            return CycleDecision(
                False,
                "posting_window_closed",
                False,
                "Candidate preparation window is closed: "
                f"{local_now.strftime('%H:%M')} {posting_timezone}; "
                "scheduled window is "
                f"{active_window_start.strftime('%H:%M')}-"
                f"{posting_window_end.strftime('%H:%M')}.",
                0,
            )

    day = now.astimezone(timezone.utc).date()
    snapshot = budget.usage(day)
    queued = (
        (queued_candidates or (lambda _platform: 0))(config.post_destination)
        if config.candidate_queue_enabled
        else 0
    )
    queue_needs_refill = (
        config.candidate_queue_enabled
        and queued < config.candidate_queue_target_depth
    )

    per_run_scrapes = config.reservation.scraper_runs
    if (
        per_run_scrapes > 0
        and not config.retry_until_post
        and not queue_needs_refill
        and not search_requested
    ):
        if snapshot.allocated.scraper_runs >= config.runs_per_day * per_run_scrapes:
            return CycleDecision(
                False,
                "cadence_met",
                False,
                f"Discovery already ran {config.runs_per_day} time(s) today; "
                "skipping to hold the daily cadence.",
                0,
            )
        if config.runs_per_day > 1 and _scraper_runs_in_current_slot(
            budget, now=now, runs_per_day=config.runs_per_day
        ) >= per_run_scrapes:
            return CycleDecision(
                False,
                "cadence_met",
                False,
                "Discovery already ran in the current UTC cadence slot; "
                "waiting for the next slot.",
                0,
            )

    if config.max_posts_per_destination > 0:
        since = datetime.combine(
            local_now.date(),
            datetime_time.min,
            tzinfo=local_now.tzinfo,
        ).astimezone(timezone.utc)
        posted = posts_today(config.post_destination, since)
        if posted >= config.max_posts_per_destination:
            return CycleDecision(
                False,
                "frequency_capped",
                False,
                f"{config.post_destination.value} already reached {posted} post(s) "
                "today; skipping paid discovery.",
                0,
            )

    if config.candidate_queue_enabled:
        if queued >= config.candidate_queue_target_depth:
            return CycleDecision(
                False,
                "candidate_queue_ready",
                False,
                f"{config.post_destination.value} has {queued} approved candidate(s); "
                "waiting for the publication window.",
                0,
            )

    try:
        budget.check(config.reservation, day=day)
    except BudgetExceeded as exc:
        return CycleDecision(
            False,
            "budget_exhausted",
            True,
            budget_ceiling_message(
                exc,
                **_ceiling_counts(budget, exc, day=day),
                posts_today=_safe_posts_today(posts_today, config, now),
            ),
            EXIT_BUDGET_EXHAUSTED,
        )
    api_block = _api_budget_block(config, api_headroom)
    if api_block is not None:
        return api_block

    return CycleDecision(True, "ok", False, "Discovery cycle authorized.", 0)


def _api_budget_block(
    config: SchedulerConfig,
    api_headroom: Callable[[], Decimal] | None,
) -> CycleDecision | None:
    """Part of the budget gate: refuse a run whose worst-case API cost cannot fit."""

    required = config.api_run_budget_usd
    if required is None:
        return None
    try:
        if api_headroom is None:
            raise ApiSpendUnavailable("no Claude API spend ledger was provided")
        headroom = api_headroom()
    except ApiSpendBlocked as exc:
        return CycleDecision(
            False,
            "api_budget_exhausted",
            True,
            f"Claude API spending cannot be bounded, so no run starts: {exc}",
            EXIT_BUDGET_EXHAUSTED,
        )
    if headroom < required:
        return CycleDecision(
            False,
            "api_budget_exhausted",
            True,
            f"Claude API headroom is ${headroom}, below one run's ${required} "
            "ceiling. Runs resume when the UTC day or month rolls over.",
            EXIT_BUDGET_EXHAUSTED,
        )
    return None


def _time_is_within_window(
    value: datetime_time,
    *,
    start: datetime_time,
    end: datetime_time,
) -> bool:
    """Return whether a local wall-clock time is inside a bounded daily window."""

    if start < end:
        return start <= value < end
    if start > end:
        return value >= start or value < end
    return False


def run_scheduled_cycle(
    config: SchedulerConfig,
    budget: RunBudget,
    *,
    notify: NotifyHook,
    posts_today: Callable[[Platform, datetime], int],
    now: datetime,
    run: Callable[[SchedulerConfig, RunBudget], int] = run_cycle,
    queued_candidates: Callable[[Platform], int] | None = None,
    request_store: Any | None = None,
    api_headroom: Callable[[], Decimal] | None = None,
) -> int:
    """Gate, run (or skip), and notify for exactly one cycle. Pure of timers/locks.

    ``request_store`` is where an operator's Telegram commands are recorded. A
    pending search lifts the daily cadence and is consumed only once the cycle
    is actually authorized, so a run blocked on budget leaves the ask standing
    for the next one rather than swallowing it.
    """

    if config.dry_run:
        try:
            return run(config, budget)
        except BudgetExceeded as exc:
            # Preserve the pre-refactor dry-run contract: report + return 75,
            # do NOT page (dry-run is a validation mode).
            print(str(exc), file=sys.stderr)
            return EXIT_BUDGET_EXHAUSTED

    pending_searches = _pending_search_request_ids(request_store)
    decision = evaluate_cycle(
        config,
        budget,
        posts_today=posts_today,
        now=now,
        queued_candidates=queued_candidates,
        search_requested=bool(pending_searches),
        api_headroom=api_headroom,
    )
    if not decision.should_run:
        print(
            json.dumps(
                {"cycle_skipped": decision.reason, "message": decision.message},
                sort_keys=True,
            )
        )
        if decision.alert:
            _emit_notification(notify, decision.reason, decision.message)
        return decision.exit_code

    # Consumed here and not earlier: a cycle the request could not unblock must
    # leave it standing, or an ask made during a budget freeze is lost silently.
    _consume_requests(request_store, pending_searches)

    try:
        return_code = run(config, budget)
    except BudgetExceeded as exc:
        _emit_notification(
            notify,
            "budget_exhausted",
            budget_ceiling_message(exc, **_ceiling_counts(budget, exc)),
        )
        return EXIT_BUDGET_EXHAUSTED

    _notify_child_outcome(
        notify,
        return_code,
        runs_dir=config.runs_dir,
        expected_thread_id=_pipeline_option_value(
            config.pipeline_args,
            "--thread-id",
        ),
    )
    return return_code


def _child_diagnostic_payload(
    runs_dir: Path | None = None,
    *,
    expected_exit_code: int | None = None,
    expected_thread_id: str | None = None,
) -> dict[str, Any] | None:
    """Read the child handoff only when it belongs to the expected run."""

    root = runs_dir if runs_dir is not None else PROJECT_DIR / "runs"
    try:
        payload = json.loads(
            (root / DISCOVERY_REASONS_FILENAME).read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    if expected_exit_code is not None and payload.get("exit_code") != expected_exit_code:
        return None
    # Two route supervisors share runs/. A second child can finish between the
    # first child's exit and this read, so never attribute its reason to this run.
    if (
        expected_thread_id is not None
        and payload.get("thread_id") != expected_thread_id
    ):
        return None
    return payload


def _discovery_reason_detail(
    runs_dir: Path | None = None,
    *,
    expected_exit_code: int | None = None,
    expected_thread_id: str | None = None,
) -> str:
    """Append the child's own rejection reasons to an empty-discovery alert.

    The child is a separate process, so this side only sees an exit code. Every
    empty run therefore produced the identical sentence, which is how a config
    value that rejected every single candidate stayed invisible for eleven days.
    The child now leaves its reasons behind; read them if they are there.
    """

    payload = _child_diagnostic_payload(
        runs_dir,
        expected_exit_code=expected_exit_code,
        expected_thread_id=expected_thread_id,
    )
    if payload is None:
        return ""
    reasons = payload.get("reasons")
    if not isinstance(reasons, list) or not reasons:
        return ""
    lines = "\n".join(f"- {str(reason)[:200]}" for reason in reasons[-5:])
    return f"\n\nWhat the run actually reported:\n{lines}"


def _stale_before(budget: RunBudget, utc_now: datetime) -> str | None:
    """Cutoff below which a reserved row no longer holds a cadence slot either."""

    ttl_seconds = budget.reservation_ttl_seconds
    if ttl_seconds is None:
        return None
    return (utc_now - timedelta(seconds=ttl_seconds)).isoformat()


def _reservation_ttl_seconds(config) -> float:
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


def _notify_child_outcome(
    notify: NotifyHook,
    return_code: int,
    *,
    runs_dir: Path | None = None,
    expected_thread_id: str | None = None,
) -> None:
    if return_code == 0:
        return
    if return_code == EXIT_BUDGET_EXHAUSTED:
        _emit_notification(
            notify,
            "budget_exhausted",
            "Discovery stopped because a daily ceiling is already used up.",
        )
        return
    if return_code == EXIT_PIPELINE_NO_SUITABLE_VIDEO:
        _emit_notification(
            notify,
            "no_suitable_video",
            "Discovery finished but found no source video that passed the quality "
            "and rights gates."
            + _discovery_reason_detail(
                runs_dir,
                expected_exit_code=EXIT_PIPELINE_NO_SUITABLE_VIDEO,
                expected_thread_id=expected_thread_id,
            ),
        )
        return
    if return_code == EXIT_TIMEOUT:
        _emit_notification(
            notify, "error", "The discovery run exceeded its timeout and was terminated."
        )
        return
    diagnostic = _child_diagnostic_payload(
        runs_dir,
        expected_exit_code=return_code,
        expected_thread_id=expected_thread_id,
    )
    category = str((diagnostic or {}).get("category") or "pipeline")
    summary = str((diagnostic or {}).get("summary") or "").strip()
    if category == "watermark_removal":
        kind = "watermark_failed"
        message = summary or "The source watermark could not be removed safely."
    elif category == "render":
        kind = "render_failed"
        message = summary or "The renderer produced no usable video."
    elif category == "preflight":
        kind = "preflight_failed"
        message = summary or "Pipeline preflight failed."
    elif category == "discovery":
        kind = "discovery_failed"
        message = summary or "Source discovery failed before a candidate was selected."
    else:
        kind = "error"
        message = f"The pipeline failed with exit code {return_code}."
        if summary:
            message += f" {summary}"
        else:
            message += _discovery_reason_detail(
                runs_dir,
                expected_exit_code=return_code,
                expected_thread_id=expected_thread_id,
            )
    _emit_notification(notify, kind, message)


def _pipeline_option_value(arguments: Sequence[str], option: str) -> str | None:
    """Return one scalar child option without invoking its parser again."""

    for index, value in enumerate(arguments):
        if value == option and index + 1 < len(arguments):
            return str(arguments[index + 1])
        prefix = f"{option}="
        if value.startswith(prefix):
            return value[len(prefix) :]
    return None


def _default_request_store(settings: object | None = None) -> Any | None:
    """The Telegram command-request store, or None if it cannot be opened.

    Imported here rather than at module scope: the scheduler runs in
    environments where Telegram is not configured at all, and being unable to
    read an operator's requests is not a reason to stop discovering.
    """

    try:
        from services.telegram_review_registry import TelegramReviewRegistry

        return TelegramReviewRegistry.from_settings(settings)
    except Exception as exc:  # noqa: BLE001 - discovery outranks command intake
        print(
            f"scheduler could not open the command request store: "
            f"{exc.__class__.__name__}",
            file=sys.stderr,
        )
        return None


def _pending_search_request_ids(request_store: Any | None) -> list[int]:
    """Ids of operator search requests waiting to be honoured.

    Only ``search_videos`` counts. A pending /retry or /approve must never start
    a paid discovery run as a side effect of being recorded.
    """

    if request_store is None:
        return []
    try:
        pending = request_store.pending_requests()
    except Exception as exc:  # noqa: BLE001 - a broken store must not stop cycling
        print(
            f"scheduler could not read command requests: {exc.__class__.__name__}",
            file=sys.stderr,
        )
        return []
    return [
        int(row["id"])
        for row in pending
        if str(row.get("action") or "") == "search_videos"
    ]


def _consume_requests(request_store: Any | None, request_ids: list[int]) -> None:
    """Close out honoured requests; failing to is not worth ending a cycle over."""

    if request_store is None:
        return
    for request_id in request_ids:
        try:
            request_store.mark_request_consumed(request_id)
        except Exception as exc:  # noqa: BLE001 - the cycle is already authorized
            print(
                f"scheduler could not close request {request_id}: "
                f"{exc.__class__.__name__}",
                file=sys.stderr,
            )


def _ceiling_counts(
    budget: RunBudget,
    exc: BudgetExceeded,
    *,
    day: object = None,
) -> dict[str, object]:
    """How much of the hit ceiling is used, and what the ceiling is.

    Every resource name BudgetExceeded raises maps onto its BudgetAmounts field
    by lowercasing and underscoring: "scraper USD", "GPU seconds" and
    "YouTube quota units" all round-trip. Falls back to the numbers the
    exception already carries if that ever stops being true.
    """

    field = str(exc.resource).replace(" ", "_").casefold()
    try:
        snapshot = budget.usage(day) if day is not None else budget.usage()
        used = getattr(snapshot.allocated, field)
        available = getattr(snapshot.available, field)
        return {"used": used, "limit": used + available}
    except Exception:  # noqa: BLE001 - a message must never block the decision
        return {"used": exc.requested, "limit": exc.available}


def _safe_posts_today(
    posts_today: Callable[[Platform, datetime], int],
    config: SchedulerConfig,
    now: datetime,
) -> int | None:
    """Posts published today, or None rather than a guess."""

    try:
        since = datetime.combine(
            now.astimezone(timezone.utc).date(),
            datetime_time.min,
            tzinfo=timezone.utc,
        )
        return posts_today(config.post_destination, since)
    except Exception:  # noqa: BLE001 - the count is context, not the decision
        return None


def budget_ceiling_message(
    exc: BudgetExceeded,
    *,
    used: object,
    limit: object,
    posts_today: int | None = None,
) -> str:
    """Say which daily ceiling stopped the cycle, and what it bought.

    Deliberately avoids the words budget, spend and cost. Nothing here is
    billed - the LLM is local and the scraper is free - and the old wording sent
    the operator hunting for an invoice while the real story, renders being
    consumed by failures, stayed invisible. The counts are the story: ten
    renders and nothing posted says it in one line.
    """

    resource = str(exc.resource).strip() or "daily"
    detail = f"{used}/{limit} {resource} used today"
    if posts_today is not None:
        detail += f", {posts_today} posted"
    return f"{detail}. Resets 00:00 UTC."


def _emit_notification(notify: NotifyHook, kind: str, message: str) -> None:
    try:
        notify(kind, message)
    except Exception as exc:  # noqa: BLE001 - alerts must never crash the scheduler
        print(
            f"scheduler notification failed: {exc.__class__.__name__}", file=sys.stderr
        )


def default_notifier(settings: object | None = None) -> NotifyHook:
    """Build the production Telegram notifier (mock-aware, best-effort)."""

    from services.telegram import default_scheduler_notifier

    return default_scheduler_notifier(settings)


def default_posts_counter(
    runs_dir: Path = PROJECT_DIR / "runs",
) -> Callable[[Platform, datetime], int]:
    """Count today's successful posts per destination from the shared publish ledger."""

    from services.publish_ledger import PublishLedger

    ledger = PublishLedger(runs_dir=runs_dir)

    def counter(destination: Platform, since: datetime) -> int:
        return ledger.successful_publish_count(
            destination_platform=destination, since=since
        )

    return counter


def default_candidate_queue_counter(
    runs_dir: Path = PROJECT_DIR / "runs",
) -> Callable[[Platform], int]:
    """Count approved primary and backup candidates from private local state."""

    from services.candidate_queue import CandidateQueue

    queue = CandidateQueue(runs_dir=runs_dir)
    queue.prune_expired()

    def counter(destination: Platform) -> int:
        return queue.queued_count(destination)

    return counter


def resolve_pipeline_invocation(pipeline_args: Sequence[str]) -> PipelineInvocation:
    """Parse the real child CLI once so every scheduler gate uses its semantics."""

    from run_pipeline import (
        _resolve_backup_accounts,
        _resolve_discovery_targets,
        _resolve_platforms,
        parse_args as parse_pipeline_args,
    )

    normalized = tuple(_normalize_pipeline_args(pipeline_args))
    child_args = parse_pipeline_args(normalized)
    source, destination = _resolve_platforms(child_args)
    mode, targets = _resolve_discovery_targets(child_args, source_platform=source)
    # The child reserves for two discovery passes when a backup tier exists, so
    # the scheduler's pre-flight reservation has to see the same tier or its
    # daily ceiling is computed against a smaller worst case than is spendable.
    backup_targets = _resolve_backup_accounts(
        child_args,
        source_platform=source,
        discovery_mode=mode,
        discovery_targets=list(targets),
    )
    runs_dir = _project_path(Path(child_args.runs_dir)).resolve()
    return PipelineInvocation(
        pipeline_args=normalized,
        discovery_targets=tuple(targets),
        backup_targets=tuple(backup_targets),
        source=source,
        destination=destination,
        runs_dir=runs_dir,
        budget_db_path=runs_dir / "run_budget.sqlite",
    )


def resolve_registry_invocation(
    invocation: PipelineInvocation,
    settings: Any,
    *,
    now: datetime | None = None,
) -> PipelineInvocation:
    """Replace static TikTok profile arguments with healthy registered sources."""

    if (
        not settings.source_registry_enabled
        or invocation.source != Platform.TIKTOK
        or invocation.destination != Platform.YOUTUBE_SHORTS
    ):
        return invocation
    from run_pipeline import parse_args as parse_pipeline_args
    from services.source_registry import SourceRegistry

    child_args = parse_pipeline_args(invocation.pipeline_args)
    if child_args.discovery_mode not in (None, "profiles"):
        return invocation
    registry = SourceRegistry(settings, runs_dir=invocation.runs_dir)
    registry.register_many(
        # Both tiers are tracked, so a quarantined backup is skipped for the
        # same reasons a quarantined primary is.
        [*invocation.discovery_targets, *invocation.backup_targets],
        source_platform=invocation.source,
        destination_platform=invocation.destination,
        now=now,
    )
    accounts = registry.active_accounts(
        source_platform=invocation.source,
        destination_platform=invocation.destination,
        now=now,
    )
    if not accounts:
        raise ValueError(
            "source registry has no healthy or due TikTok profiles for YouTube"
        )
    if not invocation.backup_targets:
        updated = _replace_option_values(
            invocation.pipeline_args,
            "--accounts",
            accounts,
        )
        return resolve_pipeline_invocation(updated)

    # With tiers configured the registry must respect them, or the healthy
    # backups it returns would be written straight into --accounts and collide
    # with the "a backup cannot repeat a primary" rule, failing the whole cycle.
    configured_primaries = {
        account.strip().casefold().lstrip("@")
        for account in invocation.discovery_targets
    }
    primary_accounts = [
        account
        for account in accounts
        if account.strip().casefold().lstrip("@") in configured_primaries
    ]
    backup_accounts = [
        account
        for account in accounts
        if account.strip().casefold().lstrip("@") not in configured_primaries
    ]
    if not primary_accounts:
        # Tiering is a preference, not a reason to go dark: with every primary
        # quarantined, the healthy backups become this cycle's primary tier.
        primary_accounts, backup_accounts = backup_accounts, []
    updated = _replace_option_values(
        invocation.pipeline_args,
        "--accounts",
        primary_accounts,
    )
    updated = _replace_option_values(updated, "--backup-accounts", backup_accounts)
    return resolve_pipeline_invocation(updated)


def _replace_option_values(
    arguments: Sequence[str],
    option: str,
    values: Sequence[str],
) -> tuple[str, ...]:
    """Replace one argparse ``nargs='+'`` option without touching other flags."""

    normalized = list(arguments)
    try:
        start = normalized.index(option)
    except ValueError:
        return tuple([*normalized, option, *values])
    end = start + 1
    while end < len(normalized) and not normalized[end].startswith("--"):
        end += 1
    return tuple([*normalized[: start + 1], *values, *normalized[end:]])


def _validate_derived_configuration(
    args: argparse.Namespace,
    *,
    invocation: PipelineInvocation,
    ceilings: DailyCeilings,
    reservation: BudgetAmounts,
) -> None:
    if args.budget_db is not None:
        asserted_path = _project_path(args.budget_db).resolve()
        if asserted_path != invocation.budget_db_path:
            raise ValueError(
                "--budget-db contradicts the child --runs-dir; expected "
                f"{invocation.budget_db_path}"
            )
    if (
        args.post_destination is not None
        and Platform(args.post_destination) != invocation.destination
    ):
        raise ValueError(
            "--post-destination contradicts the child route/destination; expected "
            f"{invocation.destination.value}"
        )

    assertions = {
        "--max-daily-scraper-usd": (
            args.max_daily_scraper_usd,
            ceilings.scraper_usd,
        ),
        "--max-daily-scraper-runs": (
            args.max_daily_scraper_runs,
            ceilings.scraper_runs,
        ),
        "--max-daily-renders": (args.max_daily_renders, ceilings.renders),
        "--max-daily-publish-attempts": (
            args.max_daily_publish_attempts,
            ceilings.publish_attempts,
        ),
        "--reserve-scraper-usd": (
            args.reserve_scraper_usd,
            reservation.scraper_usd,
        ),
        "--reserve-scraper-runs": (
            args.reserve_scraper_runs,
            reservation.scraper_runs,
        ),
        "--reserve-renders": (args.reserve_renders, reservation.renders),
        "--reserve-publish-attempts": (
            args.reserve_publish_attempts,
            reservation.publish_attempts,
        ),
    }
    for option, (asserted, derived) in assertions.items():
        if asserted is not None and asserted != derived:
            raise ValueError(
                f"{option}={asserted} contradicts the child-derived value {derived}"
            )


def _derive_budget_configuration(
    settings: Any,
    discovery_targets: Sequence[str],
    *,
    source_platform: Platform,
    backup_targets: Sequence[str] = (),
) -> tuple[DailyCeilings, BudgetAmounts]:
    from run_pipeline import _required_budget_amounts

    ceilings = DailyCeilings(
        scraper_usd=settings.run_budget_max_daily_scraper_usd,
        scraper_runs=settings.run_budget_max_daily_scraper_runs,
        renders=settings.run_budget_max_daily_renders,
        publish_attempts=settings.run_budget_max_daily_publish_attempts,
    )
    reservation = (
        _required_budget_amounts(
            settings,
            list(discovery_targets),
            source_platform=source_platform,
            backup_targets=list(backup_targets),
        )
        if settings.run_budget_enabled and not settings.use_mock_scraper
        else BudgetAmounts()
    )
    return ceilings, reservation


def _daily_post_goal_enabled(
    settings: Any,
    invocation: PipelineInvocation,
) -> bool:
    """Enable outcome-based retries for one free, public destination route."""

    if invocation.destination == Platform.YOUTUBE_SHORTS:
        enabled = bool(settings.scheduler_youtube_daily_post_goal_enabled)
        if enabled and (
            settings.youtube_privacy_status != "public"
            or not settings.allow_public_posts
        ):
            raise ValueError(
                "the YouTube daily post goal requires YOUTUBE_PRIVACY_STATUS=public "
                "and ALLOW_PUBLIC_POSTS=true"
            )
    elif invocation.destination == Platform.TIKTOK:
        enabled = bool(settings.scheduler_tiktok_daily_post_goal_enabled)
        if enabled and (
            settings.tiktok_privacy_level != "PUBLIC_TO_EVERYONE"
            or not settings.allow_public_posts
            or not settings.tiktok_client_audited
            or not settings.tiktok_publish_enabled
        ):
            raise ValueError(
                "the TikTok daily post goal requires TIKTOK_PRIVACY_LEVEL="
                "PUBLIC_TO_EVERYONE, ALLOW_PUBLIC_POSTS=true, "
                "TIKTOK_CLIENT_AUDITED=true, and TIKTOK_PUBLISH_ENABLED=true"
            )
    else:
        enabled = False
    if enabled and settings.discovery_may_use_paid_provider(invocation.source):
        raise ValueError(
            "the daily post goal requires local discovery with paid "
            "fallback disabled"
        )
    return enabled


def _youtube_daily_post_goal_enabled(
    settings: Any,
    invocation: PipelineInvocation,
) -> bool:
    """Backward-compatible wrapper retained for callers and focused tests."""

    return _daily_post_goal_enabled(settings, invocation)


def _set_child_artifact_environment(runs_dir: Path) -> None:
    os.environ.update(
        {
            "AUDIT_RUNS_DIR": str(runs_dir),
            "PUBLISH_LEDGER_PATH": str(runs_dir / "publish_ledger.sqlite"),
            "RIGHTS_LEDGER_PATH": str(runs_dir / "rights_ledger.sqlite"),
            "QUALITY_BENCHMARK_PATH": str(runs_dir / "quality_reviews.sqlite"),
            "REVIEWER_FEEDBACK_PATH": str(runs_dir / "reviewer_feedback.sqlite"),
            "RUN_BUDGET_PATH": str(runs_dir / "run_budget.sqlite"),
            "CANDIDATE_QUEUE_PATH": str(runs_dir / "candidate_queue.sqlite"),
            "SOURCE_REGISTRY_PATH": str(runs_dir / "source_registry.sqlite"),
            "TELEGRAM_REVIEW_REGISTRY_PATH": str(
                runs_dir / "telegram_reviews.sqlite"
            ),
            "TELEGRAM_NOTIFICATION_STATE_PATH": str(
                runs_dir / "telegram_notifications.sqlite"
            ),
            "RENDER_TELEMETRY_PATH": str(runs_dir / "render_telemetry.sqlite"),
            "CREATIVE_EXPERIMENT_LEDGER_PATH": str(
                runs_dir / "creative_experiments.sqlite"
            ),
            "YOUTUBE_PERFORMANCE_LEDGER_PATH": str(
                runs_dir / "youtube_performance.sqlite"
            ),
            "SOURCE_WATERMARK_QUARANTINE_PATH": str(
                runs_dir / "watermark-quarantine.sqlite"
            ),
        }
    )


def _scraper_runs_in_current_slot(
    budget: RunBudget, *, now: datetime, runs_per_day: int
) -> int:
    utc_now = now.astimezone(timezone.utc)
    day_start = datetime(
        utc_now.year, utc_now.month, utc_now.day, tzinfo=timezone.utc
    )
    slot_seconds = 86_400 / runs_per_day
    slot_index = min(
        int((utc_now - day_start).total_seconds() // slot_seconds), runs_per_day - 1
    )
    slot_start = day_start + timedelta(seconds=slot_index * slot_seconds)
    slot_end = slot_start + timedelta(seconds=slot_seconds)
    with sqlite3.connect(budget.path) as connection:
        row = connection.execute(
            """
            SELECT COALESCE(SUM(scraper_runs), 0)
            FROM reservations
            WHERE state IN ('reserved', 'committed')
              AND created_at >= ? AND created_at < ?
              AND (state = 'committed' OR ? IS NULL OR created_at >= ?)
            """,
            (
                slot_start.isoformat(),
                slot_end.isoformat(),
                _stale_before(budget, utc_now),
                _stale_before(budget, utc_now),
            ),
        ).fetchone()
    return int(row[0]) if row is not None else 0


def _is_anthropic_secret_name(key: str) -> bool:
    """Every ANTHROPIC_* variable except the pipeline's own non-secret settings.

    The key lives in the Keychain and is read by the process that needs it; no
    child process inherits it, or anything else Anthropic-shaped, from here.
    """

    from config import Settings

    upper = key.upper()
    if not upper.startswith("ANTHROPIC_"):
        return False
    return upper not in {
        name.upper() for name in Settings.model_fields if name.startswith("anthropic_")
    }


def _application_environment_keys() -> frozenset[str]:
    from config import Settings

    return frozenset(
        {name.upper() for name in Settings.model_fields} | _DIRECT_LIVE_ENV_KEYS
    )


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    # Without this, launchd's SIGTERM kills the scheduler outright and the
    # pipeline child (its own session) keeps rendering as an orphan.
    signal.signal(signal.SIGTERM, _raise_keyboard_interrupt)
    invocation = resolve_pipeline_invocation(args.pipeline_args)

    _set_child_artifact_environment(invocation.runs_dir)
    from config import get_settings

    get_settings.cache_clear()
    settings = get_settings()
    notify = default_notifier(settings)
    try:
        invocation = resolve_registry_invocation(invocation, settings)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        _emit_notification(notify, "error", _preflight_failure_message(exc))
        return 2
    ceilings, reservation = _derive_budget_configuration(
        settings,
        invocation.discovery_targets,
        source_platform=invocation.source,
        backup_targets=invocation.backup_targets,
    )
    try:
        retry_until_post = _daily_post_goal_enabled(settings, invocation)
        _validate_derived_configuration(
            args,
            invocation=invocation,
            ceilings=ceilings,
            reservation=reservation,
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        _emit_notification(notify, "error", _preflight_failure_message(exc))
        return 2
    config = SchedulerConfig(
        once=args.once,
        dry_run=args.dry_run,
        interval_seconds=args.interval,
        jitter_seconds=args.jitter,
        timeout_seconds=args.timeout,
        terminate_grace_seconds=args.terminate_grace,
        lock_path=_project_path(args.lock_path),
        pipeline_args=invocation.pipeline_args,
        reservation=reservation,
        runs_per_day=args.runs_per_day or settings.scheduler_runs_per_day,
        max_posts_per_destination=(
            1
            if retry_until_post
            else (
                settings.max_daily_posts_per_destination
                if args.max_posts_per_destination is None
                else args.max_posts_per_destination
            )
        ),
        post_destination=invocation.destination,
        budget_db_path=invocation.budget_db_path,
        runs_dir=invocation.runs_dir,
        resource_preflight_enabled=settings.resource_preflight_enabled,
        resource_min_free_disk_gb=settings.resource_min_free_disk_gb,
        resource_max_load_per_core=settings.resource_max_load_per_core,
        pause_on_battery=settings.scheduler_pause_on_battery,
        posting_window_enabled=settings.scheduler_posting_window_enabled,
        posting_timezone=settings.scheduler_timezone,
        posting_timezone_after_transition=(
            settings.scheduler_timezone_after_transition
        ),
        posting_timezone_transition_at=(
            settings.scheduler_timezone_transition_at
        ),
        posting_window_start=settings.scheduler_posting_window_start,
        posting_window_end=settings.scheduler_posting_window_end,
        posting_windows_by_weekday=settings.scheduler_posting_windows(),
        retry_until_post=retry_until_post,
        candidate_queue_enabled=settings.candidate_queue_enabled,
        candidate_queue_target_depth=settings.candidate_queue_target_depth,
        candidate_preparation_window_start=(
            settings.candidate_preparation_window_start
        ),
        api_run_budget_usd=(
            settings.anthropic_run_budget_usd if settings.uses_anthropic_api() else None
        ),
    )

    clock = lambda: datetime.now(timezone.utc)  # noqa: E731

    def api_headroom() -> Decimal:
        return ledger_from_settings(settings, clock=clock).run_headroom()

    budget = RunBudget(
        invocation.budget_db_path,
        ceilings,
        clock=clock,
        reservation_ttl_seconds=_reservation_ttl_seconds(config),
    )
    posts_today = default_posts_counter(invocation.runs_dir)
    queued_candidates = (
        default_candidate_queue_counter(invocation.runs_dir)
        if config.candidate_queue_enabled
        else None
    )
    request_store = _default_request_store(settings)

    try:
        with single_instance_lock(config.lock_path):
            while True:
                return_code = run_scheduled_cycle(
                    config,
                    budget,
                    notify=notify,
                    posts_today=posts_today,
                    now=clock(),
                    queued_candidates=queued_candidates,
                    request_store=request_store,
                    api_headroom=api_headroom,
                )
                if config.once or config.dry_run:
                    return return_code
                delay = max(
                    min(1.0, config.interval_seconds),
                    config.interval_seconds
                    + random.uniform(-config.jitter_seconds, config.jitter_seconds),
                )
                print(
                    json.dumps(
                        {"pipeline_exit_code": return_code, "next_run_seconds": delay},
                        sort_keys=True,
                    )
                )
                time.sleep(delay)
    except AlreadyRunningError as exc:
        print(str(exc), file=sys.stderr)
        _emit_notification(
            notify,
            "error",
            "Another scheduler instance holds the run lock; this cycle did no "
            "discovery work.",
        )
        return 73
    except KeyboardInterrupt:
        return 130


def _preflight_failure_message(exc: ValueError) -> str:
    """Describe a pre-flight failure that stops the cycle before any child runs."""

    return (
        f"Scheduler configuration is invalid, so no discovery ran: {exc}. "
        "Every following cycle fails the same way until the configuration is fixed."
    )


def _raise_keyboard_interrupt(_signum: int, _frame: object) -> None:
    """Route LaunchAgent termination through the child process-group cleanup."""

    raise KeyboardInterrupt


@contextmanager
def single_instance_lock(path: Path) -> Iterator[None]:
    """Hold a non-blocking advisory lock for the scheduler lifetime."""

    expanded = path.expanduser()
    if expanded.is_symlink() or expanded.parent.is_symlink():
        raise ValueError("scheduler lock path must not use a symlink")
    parent = expanded.parent.resolve()
    parent_existed = parent.exists()
    parent.mkdir(parents=True, exist_ok=True)
    metadata = parent.stat(follow_symlinks=False)
    if not stat.S_ISDIR(metadata.st_mode):
        raise ValueError("scheduler lock parent must be a directory")
    if hasattr(os, "getuid") and metadata.st_uid != os.getuid():
        raise PermissionError("scheduler lock parent must be owned by the current user")
    if not parent_existed:
        parent.chmod(0o700)
    lock_path = parent / expanded.name
    flags = os.O_RDWR | os.O_CREAT
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(lock_path, flags, 0o600)
    os.fchmod(fd, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise AlreadyRunningError(
                f"another scheduler instance holds {lock_path}"
            ) from exc
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _normalize_pipeline_args(arguments: Sequence[str]) -> list[str]:
    normalized = list(arguments)
    if normalized[:1] == ["--"]:
        normalized = normalized[1:]
    if not normalized:
        normalized = list(DEFAULT_PIPELINE_ARGS)
    for argument in normalized:
        flag = argument.split("=", 1)[0]
        if flag in _FORBIDDEN_PIPELINE_FLAGS:
            raise ValueError(
                f"scheduler cannot pass approval or resume option {flag!r}; "
                "use approval_worker.py for reviewed resumes"
            )
    return normalized


def _validate_numeric_args(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> None:
    if args.interval <= 0:
        parser.error("--interval must be positive")
    if args.jitter < 0:
        parser.error("--jitter must be non-negative")
    if args.timeout <= 0 or args.terminate_grace <= 0:
        parser.error("--timeout and --terminate-grace must be positive")
    count_names = (
        "max_daily_scraper_runs",
        "max_daily_renders",
        "max_daily_publish_attempts",
        "reserve_scraper_runs",
        "reserve_renders",
        "reserve_publish_attempts",
    )
    if any(
        getattr(args, name) is not None and getattr(args, name) < 0
        for name in count_names
    ):
        parser.error("daily ceilings and reservations must be non-negative")
    if (
        args.max_daily_scraper_usd is not None
        and args.max_daily_scraper_usd < 0
    ) or (args.reserve_scraper_usd is not None and args.reserve_scraper_usd < 0):
        parser.error("scraper USD ceilings and reservations must be non-negative")
    if (
        args.max_posts_per_destination is not None
        and args.max_posts_per_destination < 0
    ):
        parser.error("--max-posts-per-destination must be non-negative")


def _project_path(path: Path) -> Path:
    return path if path.is_absolute() else PROJECT_DIR / path


def _stop_process_group(
    process: subprocess.Popen[bytes], terminate_grace_seconds: float
) -> None:
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        process.wait(timeout=terminate_grace_seconds)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    process.wait()


if __name__ == "__main__":
    raise SystemExit(main())
