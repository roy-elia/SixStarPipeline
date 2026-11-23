"""Publish one approved candidate during the configured audience window."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Sequence
from zoneinfo import ZoneInfo

from config import get_settings
from models import Platform
from scheduler import EXIT_TIMEOUT, _time_is_within_window, run_subprocess
from services.candidate_queue import CandidateQueue
from services.publish_ledger import PublishLedger


def _reached_the_creator_drafts(candidate: object, destination: Platform) -> bool:
    """Whether the ledger recorded a draft for this exact attempt.

    The queue records this as its own 'drafted' state, so the outcome is no
    longer rounded to a publication it is not.
    """

    try:
        record = PublishLedger(settings=get_settings()).record_for(
            candidate.thread_id,
            destination,
            candidate.render_id,
        )
    except Exception:  # noqa: BLE001 - a ledger fault must not change the outcome
        return False
    return bool(record) and str(record.get("status")) == "drafted"


PROJECT_DIR = Path(__file__).resolve().parent
APPROVAL_WORKER = PROJECT_DIR / "approval_worker.py"
EXIT_WORKER_FAILURE = 21
# Mirrors approval_worker.EXIT_TRANSIENT_ERROR without importing the graph stack
# into this dispatcher; tests assert the two stay in step.
EXIT_TRANSIENT_ERROR = 26
# A killed child (supervisor timeout) and reported store contention both leave a
# human-approved candidate publishable, so neither is a verdict on the content.
TRANSIENT_EXIT_CODES = frozenset({EXIT_TIMEOUT, EXIT_TRANSIENT_ERROR})
MAX_PUBLISH_ATTEMPTS = 3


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


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Resume one approved candidate inside the publication window."
    )
    parser.add_argument(
        "--destination",
        required=True,
        choices=(Platform.YOUTUBE_SHORTS.value, Platform.TIKTOK.value),
    )
    parser.add_argument("--runs-dir", type=Path, default=Path("runs"))
    parser.add_argument("--timeout", type=float, default=1_200.0)
    parser.add_argument("--terminate-grace", type=float, default=10.0)
    return parser.parse_args(argv)


def main(
    argv: Sequence[str] | None = None,
    *,
    now: datetime | None = None,
    runner: Callable[[Sequence[str], float, float], int] = _default_runner,
) -> int:
    args = parse_args(argv)
    settings = get_settings()
    if not settings.candidate_queue_enabled:
        print(json.dumps({"queue_dispatch": "disabled"}, sort_keys=True))
        return 0

    instant = now or datetime.now(timezone.utc)
    if instant.tzinfo is None:
        raise ValueError("queue worker clock must be timezone-aware")
    posting_timezone = settings.scheduler_timezone_at(instant)
    local_now = instant.astimezone(ZoneInfo(posting_timezone))
    posting_window_start, posting_window_end = settings.scheduler_posting_window_at(
        instant
    )
    if not _time_is_within_window(
        local_now.time(),
        start=posting_window_start,
        end=posting_window_end,
    ):
        print(
            json.dumps(
                {
                    "queue_dispatch": "posting_window_closed",
                    "local_time": local_now.strftime("%H:%M"),
                    "timezone": posting_timezone,
                },
                sort_keys=True,
            )
        )
        return 0

    destination = Platform(args.destination)
    runs_dir = args.runs_dir.expanduser().resolve()
    since = datetime.combine(
        local_now.date(),
        datetime.min.time(),
        tzinfo=local_now.tzinfo,
    ).astimezone(timezone.utc)
    ledger = PublishLedger(settings, runs_dir=runs_dir)
    if ledger.successful_publish_count(
        destination_platform=destination,
        since=since,
    ) >= 1:
        print(
            json.dumps(
                {
                    "queue_dispatch": "daily_goal_complete",
                    "destination": destination.value,
                },
                sort_keys=True,
            )
        )
        return 0

    queue = CandidateQueue(settings, runs_dir=runs_dir)
    queue.prune_expired(now=instant)
    # The lease outlives one worker run by a minute and lapses long before the
    # next dispatch, so a lease retained after a transient failure returns to
    # 'queued' through claim_next's expired-lease recovery.
    candidate = queue.claim_next(
        destination,
        now=instant,
        lease_seconds=min(max(int(args.timeout + 60), 60), 14_400),
    )
    if candidate is None:
        print(
            json.dumps(
                {
                    "queue_dispatch": "empty",
                    "destination": destination.value,
                },
                sort_keys=True,
            )
        )
        return 0

    command = (
        sys.executable,
        str(APPROVAL_WORKER),
        "--thread-id",
        candidate.thread_id,
        "--checkpoint-db",
        str(candidate.checkpoint_db),
        "--runs-dir",
        str(candidate.runs_dir),
        "--resume-queued",
    )
    result = runner(
        command,
        args.timeout,
        args.terminate_grace,
    )
    if result != 0:
        current = queue.get_for_thread(candidate.thread_id)
        # A draft upload succeeds while the worker still exits non-zero: it
        # produces no share URL and no publication, which is what the exit code
        # actually measures. The ledger is the authority on whether anything
        # reached TikTok, so consult it before believing the exit code.
        drafted = _reached_the_creator_drafts(candidate, destination)
        # `attempts` was incremented by the claim above, so this bounds a broken
        # candidate at MAX_PUBLISH_ATTEMPTS leases instead of retrying forever.
        # A draft is never retryable: the upload already happened, and retrying
        # puts a second copy of the same clip in the creator's inbox.
        retryable = (
            not drafted
            and result in TRANSIENT_EXIT_CODES
            and candidate.attempts < MAX_PUBLISH_ATTEMPTS
        )
        if current is not None and current.state == "publishing" and not retryable:
            if drafted:
                queue.mark_drafted(candidate.candidate_id)
            else:
                queue.mark_failed(candidate.candidate_id, f"worker_exit_{result}")
        print(
            json.dumps(
                {
                    "queue_dispatch": "retryable_failure" if retryable else "failed",
                    "attempts": candidate.attempts,
                    "candidate_id": candidate.candidate_id,
                    "destination": destination.value,
                    "exit_code": result,
                },
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return EXIT_WORKER_FAILURE

    print(
        json.dumps(
            {
                "queue_dispatch": "completed",
                "candidate_id": candidate.candidate_id,
                "destination": destination.value,
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
