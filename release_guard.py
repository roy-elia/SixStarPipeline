"""Fail a release when its change class violates the render error budget."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Sequence, cast

from config import get_settings
from services.release_policy import ChangeClass, assess_render_change_policy
from services.render_telemetry import RenderTelemetryStore


CHANGE_CLASSES: tuple[ChangeClass, ...] = (
    "feature",
    "reliability",
    "security",
    "compliance",
    "observability",
    "emergency",
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--change-class", choices=CHANGE_CLASSES, required=True)
    parser.add_argument(
        "--runs-dir",
        type=Path,
        default=None,
        help="Optional runs directory; defaults to the configured production paths.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = get_settings()
    path = (
        args.runs_dir.expanduser() / settings.render_telemetry_path.name
        if args.runs_dir is not None
        else settings.render_telemetry_path
    )
    render_slo = RenderTelemetryStore(settings, path=path).summary()
    verdict = assess_render_change_policy(
        render_slo,
        change_class=cast(ChangeClass, args.change_class),
    )
    print(json.dumps({"render_slo": render_slo, "release_policy": verdict}, indent=2))
    return 0 if verdict["allowed"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
