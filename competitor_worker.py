"""Capture competing channels' public metadata and report what outperforms."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Sequence

from config import get_settings
from scheduler import AlreadyRunningError, single_instance_lock
from services.competitor_intelligence import (
    CompetitorIntelligenceService,
    CompetitorIntelligenceStore,
)


DEFAULT_LOCK_PATH = Path("runs/competitor_worker.lock")


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Capture competitor metadata and rank what outperforms.",
    )
    parser.add_argument(
        "--channels",
        nargs="*",
        default=None,
        help="Handles to capture; defaults to COMPETITOR_INTELLIGENCE_CHANNELS.",
    )
    parser.add_argument(
        "--report-only",
        action="store_true",
        help="Rank what is already stored without fetching anything.",
    )
    parser.add_argument(
        "--top",
        type=int,
        default=20,
        help="How many ranked patterns to print.",
    )
    parser.add_argument(
        "--audition",
        nargs="+",
        default=None,
        metavar="HANDLE",
        help=(
            "Measure handles against the production bar read off "
            "COMPETITOR_QUALITY_REFERENCE_CHANNELS, and capture nothing."
        ),
    )
    parser.add_argument(
        "--max-age-hours",
        type=float,
        default=None,
        help=(
            "Skip the capture when the ledger was refreshed more recently than "
            "this. For scheduled callers; omitting it always captures, because "
            "a human running the command means it now."
        ),
    )
    parser.add_argument("--lock-path", type=Path, default=DEFAULT_LOCK_PATH)
    args = parser.parse_args(argv)
    if args.max_age_hours is not None and args.max_age_hours <= 0:
        parser.error("--max-age-hours must be positive")
    return args


async def audition(service, handles: Sequence[str]) -> int:
    bar, results = await service.audition(handles)
    print(
        f"Bar read from the reference channels: >={bar.min_height:.0f}p, "
        f">={bar.min_fps:.0f}fps, {bar.min_duration:.0f}-{bar.max_duration:.0f}s, "
        f">={bar.min_vertical_share * 100:.0f}% vertical\n"
    )
    header = (
        f"{'handle':<24}{'subs':>9}{'n':>4}{'height':>8}{'fps':>5}"
        f"{'secs':>6}{'vert':>7}{'med views':>11}  verdict"
    )
    print(header)
    print("-" * len(header))
    for profile, passed, failures in results:
        verdict = "PASS" if passed else "fails: " + ", ".join(failures)
        print(f"{profile.as_line()}  {verdict}")
    passing = [profile.handle for profile, passed, _ in results if passed]
    print(f"\nPipe-separated passes: {'|'.join(passing) or '(none)'}")
    return 0


async def run(args: argparse.Namespace) -> int:
    settings = get_settings()
    if not settings.competitor_intelligence_enabled and not (
        args.report_only or args.audition
    ):
        print(
            "competitor capture is disabled; set COMPETITOR_INTELLIGENCE_ENABLED=true",
            file=sys.stderr,
        )
        return 2

    service = CompetitorIntelligenceService(settings=settings)
    if args.audition:
        return await audition(service, args.audition)
    if not args.report_only:
        store = CompetitorIntelligenceStore(settings=settings)
        if not store.is_capture_due(max_age_hours=args.max_age_hours):
            captured = store.last_captured_at()
            print(
                json.dumps(
                    {
                        "competitor_capture": "skipped_fresh",
                        "last_captured_at": captured.isoformat() if captured else None,
                        "max_age_hours": args.max_age_hours,
                    },
                    sort_keys=True,
                )
            )
            return 0
        channels = args.channels if args.channels else None
        if not (channels or settings.competitor_intelligence_channels):
            print(
                "no competitor channels configured; set "
                "COMPETITOR_INTELLIGENCE_CHANNELS or pass --channels",
                file=sys.stderr,
            )
            return 2
        summary = await service.capture(channels=channels)
        print(
            json.dumps(
                {
                    "competitor_capture": {
                        "channels_requested": summary.channels_requested,
                        "channels_captured": summary.channels_captured,
                        "videos_seen": summary.videos_seen,
                        "videos_new": summary.videos_new,
                        "failures": list(summary.failures),
                    }
                },
                sort_keys=True,
            )
        )

    counts = CompetitorIntelligenceStore(settings=settings).channel_counts()
    print(f"\nStored videos by channel: {counts or 'none yet'}")
    ranked = service.rank_patterns(limit=args.top)
    if not ranked:
        # Silence here means too little data, not "nothing works". Say which.
        print(
            "\nNo pattern has enough samples yet. Patterns need "
            "3+ videos, and a channel needs 5+ before its median is worth "
            "normalizing against."
        )
        return 0
    print("\nPatterns by median outperformance against their own channel:")
    for score in ranked:
        print(f"  {score.as_line()}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        with single_instance_lock(args.lock_path):
            return asyncio.run(run(args))
    except AlreadyRunningError as exc:
        print(str(exc), file=sys.stderr)
        return 73


if __name__ == "__main__":
    raise SystemExit(main())
