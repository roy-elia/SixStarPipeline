"""Run the weekly performance review and record the operator's decisions."""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import Sequence

from config import get_settings
from scheduler import AlreadyRunningError, single_instance_lock
from services.performance_review import (
    PerformanceReviewStore,
    render_review_lines,
    run_review,
)


DEFAULT_LOCK_PATH = Path("runs/performance_review_worker.lock")


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Weekly performance review: run it, list it, decide on it.",
    )
    parser.add_argument("--lock-path", type=Path, default=DEFAULT_LOCK_PATH)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="Review recent posts and rejects (one Claude request).")
    commands.add_parser("show", help="Print the latest review and its proposals.")
    decide = commands.add_parser("decide", help="Record a decision on a proposal.")
    decide.add_argument("proposal_id", type=int)
    decide.add_argument("decision", choices=("approve", "reject", "defer"))
    outcome = commands.add_parser("outcome", help="Record how an approved proposal fared.")
    outcome.add_argument("proposal_id", type=int)
    outcome.add_argument(
        "result", choices=("helped", "no_effect", "inconclusive", "harmed")
    )
    outcome.add_argument("--note", default=None)
    commands.add_parser("prune", help="Delete reviews past their retention window.")
    return parser.parse_args(argv)


async def run(args: argparse.Namespace) -> int:
    settings = get_settings()
    store = PerformanceReviewStore(settings=settings)
    if args.command == "show":
        review = store.latest(
            derived_allowed=settings.youtube_derived_metrics_compliance_accepted
        )
        print("\n".join(render_review_lines(review)) if review else "no review yet")
        return 0
    if args.command == "decide":
        status = {"approve": "approved", "reject": "rejected", "defer": "deferred"}[
            args.decision
        ]
        if not store.decide(args.proposal_id, status):
            print("no undecided proposal with that id", file=sys.stderr)
            return 1
        print(f"proposal {args.proposal_id}: {status}")
        return 0
    if args.command == "outcome":
        if not store.record_outcome(args.proposal_id, args.result, args.note):
            print("no approved proposal without an outcome with that id", file=sys.stderr)
            return 1
        print(f"proposal {args.proposal_id}: {args.result}")
        return 0
    if args.command == "prune":
        print(f"removed {store.prune()} review(s)")
        return 0
    outcome_run = await run_review(settings, review_store=store)
    print(f"performance review: {outcome_run.status}")
    for problem in outcome_run.problems:
        print(f"  - {problem}", file=sys.stderr)
    if outcome_run.review_id is not None:
        print(f"review {outcome_run.review_id}, cost ${outcome_run.cost_usd:.4f}")
    return 1 if outcome_run.status == "invalid" else 0


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        with single_instance_lock(args.lock_path):
            return asyncio.run(run(args))
    except AlreadyRunningError:
        print("another performance review run is active", file=sys.stderr)
        return 75


if __name__ == "__main__":
    raise SystemExit(main())
