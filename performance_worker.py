"""Collect bounded YouTube performance snapshots for published pipeline posts."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Sequence

from config import get_settings
from scheduler import AlreadyRunningError, single_instance_lock
from services.telegram import default_scheduler_notifier
from services.youtube_performance import (
    AnalyticsNotEnabledError,
    YouTubePerformanceService,
)
from services.youtube_data_lifecycle import YouTubeDataLifecycleService


DEFAULT_LOCK_PATH = Path("runs/youtube_performance_worker.lock")


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Collect due 24-hour and 72-hour YouTube post metrics."
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run one bounded collection pass and exit.",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=None,
        help="Seconds between passes; defaults from YOUTUBE_PERFORMANCE_POLL_INTERVAL_SECONDS.",
    )
    parser.add_argument("--lock-path", type=Path, default=DEFAULT_LOCK_PATH)
    parser.add_argument(
        "--no-alert",
        action="store_true",
        help="Leave failure notification to the supervising parent process.",
    )
    args = parser.parse_args(argv)
    if args.interval is not None and args.interval < 300:
        parser.error("--interval must be at least 300 seconds")
    return args


async def collect_once() -> dict[str, object]:
    settings = get_settings()
    async with YouTubePerformanceService(settings=settings) as service:
        summary = await service.collect_due()
    result: dict[str, object] = {
        "due": summary.due,
        "collected": summary.collected,
        "missing": summary.missing,
        "degraded": summary.degraded,
        "repaired": summary.repaired,
    }
    async with YouTubeDataLifecycleService(settings=settings) as lifecycle:
        audit = lifecycle.audit()
        if audit["reconciliation_due"]:
            result["data_lifecycle"] = await lifecycle.reconcile(apply=True)
        else:
            result["data_lifecycle"] = audit
    return result


async def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    settings = get_settings()
    interval = args.interval or settings.youtube_performance_poll_interval_seconds
    notifier = default_scheduler_notifier(settings)
    try:
        with single_instance_lock(args.lock_path):
            while True:
                try:
                    result = await collect_once()
                    print(json.dumps({"youtube_performance": result}, sort_keys=True))
                except AnalyticsNotEnabledError as exc:
                    # A configuration error, not a transient one: every future
                    # pass fails identically and every snapshot lands with null
                    # analytics. Say so plainly instead of degrading in silence.
                    message = (
                        f"YouTube performance collection is blind: {exc} "
                        "Enable it at console.cloud.google.com, then the missing "
                        "history is repaired automatically on the next pass."
                    )
                    print(message, file=sys.stderr)
                    if not args.no_alert:
                        notifier("error", message)
                    if args.once:
                        return 1
                except Exception as exc:  # noqa: BLE001 - best-effort sidecar
                    message = (
                        "YouTube performance collection failed: "
                        f"{exc.__class__.__name__}. Publishing was not affected."
                    )
                    print(message, file=sys.stderr)
                    if not args.no_alert:
                        notifier("error", message)
                    if args.once:
                        return 1
                if args.once:
                    return 0
                await asyncio.sleep(interval)
    except AlreadyRunningError as exc:
        print(str(exc), file=sys.stderr)
        return 73


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
