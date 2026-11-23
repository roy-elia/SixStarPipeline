"""Capture or replay sanitized pipeline policy decisions without side effects."""

from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path

from config import get_settings
from services.decision_replay import ReplayInputs, capture_snapshot, replay_snapshot


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    capture = commands.add_parser("capture")
    capture.add_argument("output", type=Path)
    capture.add_argument("--captured-at", type=datetime.fromisoformat, required=True)
    capture.add_argument("--ready-items", type=int, required=True)
    capture.add_argument("--healthy-sources", type=int, required=True)
    capture.add_argument("--blocker")
    capture.add_argument("--discovery-total-runs", type=int, required=True)
    capture.add_argument("--discovery-successful-runs", type=int, required=True)
    capture.add_argument("--original-published-this-week", action="store_true")
    replay = commands.add_parser("replay")
    replay.add_argument("snapshot", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "capture":
            inputs = ReplayInputs(
                captured_at=args.captured_at,
                ready_items=args.ready_items,
                healthy_sources=args.healthy_sources,
                blocker=args.blocker,
                discovery_total_runs=args.discovery_total_runs,
                discovery_successful_runs=args.discovery_successful_runs,
                original_published_this_week=args.original_published_this_week,
            )
            result: object = capture_snapshot(args.output, inputs, get_settings()).model_dump(mode="json")
        else:
            result = replay_snapshot(args.snapshot, get_settings())
    except (OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1
    print(json.dumps({"ok": True, "result": result}, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
