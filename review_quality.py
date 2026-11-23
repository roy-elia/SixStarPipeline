"""Command-line interface for the local quality benchmark database."""

from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path
from typing import Sequence

from services.quality_benchmark import (
    DEFAULT_MAX_EXAMPLES,
    DEFAULT_RETENTION_DAYS,
    ComponentScore,
    QualityBenchmarkStore,
    QualityComponent,
    QualityReview,
    RejectionCode,
    RejectionReason,
    ReviewDecision,
    SourceExample,
)
from services.quality_calibration import (
    calibration_summary,
    evaluate_source_gate,
    load_benchmark_cases,
    parse_recorded_asset,
    save_benchmark_case,
)


DEFAULT_DATABASE = Path("runs/quality_reviews.sqlite")
DEFAULT_CASES_DIR = Path("runs/quality_benchmark_cases")
_BENCH_COMMANDS = frozenset(
    {"bench-add", "bench-list", "bench-evaluate", "bench-calibrate"}
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Record and inspect local human quality calibration examples."
    )
    parser.add_argument("--db", type=Path, default=DEFAULT_DATABASE)
    parser.add_argument("--cases-dir", type=Path, default=DEFAULT_CASES_DIR)
    parser.add_argument("--max-examples", type=int, default=DEFAULT_MAX_EXAMPLES)
    parser.add_argument("--retention-days", type=int, default=DEFAULT_RETENTION_DAYS)
    commands = parser.add_subparsers(dest="command", required=True)

    record = commands.add_parser("record", help="Record or replace one source review.")
    record.add_argument("--platform", required=True)
    record.add_argument("--source-id")
    record.add_argument("--source-url")
    record.add_argument("--origin-account")
    record.add_argument("--published-at", type=_datetime)
    record.add_argument("--duration-seconds", type=float)
    record.add_argument("--view-count", type=int)
    record.add_argument(
        "--decision", required=True, choices=[item.value for item in ReviewDecision]
    )
    record.add_argument(
        "--score",
        action="append",
        required=True,
        metavar="COMPONENT=0..100",
        help="Repeat for each scored component.",
    )
    record.add_argument(
        "--reason",
        action="append",
        default=[],
        metavar="CODE[,COMPONENT][=DETAIL]",
        help="Structured rejection reason; repeat as needed.",
    )

    listing = commands.add_parser("list", help="List sanitized review summaries.")
    listing.add_argument("--limit", type=int, default=100)
    listing.add_argument("--decision", choices=[item.value for item in ReviewDecision])
    listing.add_argument("--platform")

    commands.add_parser("report", help="Print aggregate calibration statistics.")
    export = commands.add_parser("export", help="Export aggregate-only JSON.")
    export.add_argument("--output", type=Path, required=True)

    bench_add = commands.add_parser(
        "bench-add",
        help="Add a labeled gate-benchmark case from a recorded source asset JSON.",
    )
    bench_add.add_argument("--asset-json", type=Path, required=True)
    bench_add.add_argument(
        "--label", required=True, choices=[item.value for item in ReviewDecision]
    )
    bench_add.add_argument("--note")

    commands.add_parser(
        "bench-list", help="List sanitized benchmark case ids, platforms, and labels."
    )
    commands.add_parser(
        "bench-evaluate",
        help="Replay the current source gate over the benchmark set (no network).",
    )
    calibrate = commands.add_parser(
        "bench-calibrate",
        help="Recommend gate thresholds from labeled benchmark cases only.",
    )
    calibrate.add_argument("--target-precision", type=float, default=1.0)
    calibrate.add_argument("--min-samples", type=int, default=20)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command in _BENCH_COMMANDS:
        try:
            _run_benchmark_command(args)
        except (OSError, RuntimeError, ValueError) as exc:
            parser.error(str(exc))
        return 0
    try:
        store = QualityBenchmarkStore(
            args.db,
            max_examples=args.max_examples,
            retention_days=args.retention_days,
        )
        if args.command == "record":
            record = store.record(
                QualityReview(
                    source=SourceExample(
                        platform=args.platform,
                        source_id=args.source_id,
                        source_url=args.source_url,
                        origin_account=args.origin_account,
                        published_at=args.published_at,
                        duration_seconds=args.duration_seconds,
                        view_count=args.view_count,
                    ),
                    decision=ReviewDecision(args.decision),
                    scores=tuple(_score(value) for value in args.score),
                    rejection_reasons=tuple(_reason(value) for value in args.reason),
                )
            )
            _print_json(record.summary())
        elif args.command == "list":
            records = store.list_reviews(
                limit=args.limit,
                decision=(
                    ReviewDecision(args.decision) if args.decision is not None else None
                ),
                platform=args.platform,
            )
            _print_json([record.summary() for record in records])
        elif args.command == "report":
            _print_json(store.report().to_dict())
        elif args.command == "export":
            output = store.export_report(args.output)
            _print_json({"output": str(output), "aggregate_only": True})
        else:  # pragma: no cover - argparse guarantees a known command
            parser.error("unknown command")
    except (OSError, RuntimeError, ValueError) as exc:
        parser.error(str(exc))
    return 0


def _run_benchmark_command(args: argparse.Namespace) -> None:
    if args.command == "bench-add":
        asset = parse_recorded_asset(args.asset_json.read_text(encoding="utf-8"))
        destination = save_benchmark_case(
            args.cases_dir,
            asset=asset,
            label=ReviewDecision(args.label),
            note=args.note,
        )
        _print_json({"case": destination.name, "label": args.label})
    elif args.command == "bench-list":
        cases = load_benchmark_cases(args.cases_dir)
        _print_json(
            [
                {
                    "case_id": case.case_id[:16],
                    "platform": case.asset.platform.value,
                    "label": case.label.value,
                    "note": case.note,
                }
                for case in cases
            ]
        )
    elif args.command == "bench-evaluate":
        from config import get_settings

        cases = load_benchmark_cases(args.cases_dir)
        _print_json(evaluate_source_gate(cases, settings=get_settings()).to_dict())
    elif args.command == "bench-calibrate":
        cases = load_benchmark_cases(args.cases_dir)
        _print_json(
            calibration_summary(
                cases,
                target_precision=args.target_precision,
                min_samples=args.min_samples,
            )
        )


def _score(value: str) -> ComponentScore:
    component_text, separator, score_text = value.partition("=")
    if not separator:
        raise ValueError("scores must use COMPONENT=VALUE")
    try:
        component = QualityComponent(component_text.strip())
        score = float(score_text)
    except (ValueError, TypeError) as exc:
        choices = ", ".join(item.value for item in QualityComponent)
        raise ValueError(f"invalid score '{value}'; components: {choices}") from exc
    return ComponentScore(component, score)


def _reason(value: str) -> RejectionReason:
    structure, has_detail, detail = value.partition("=")
    parts = [part.strip() for part in structure.split(",")]
    if len(parts) not in (1, 2) or not parts[0]:
        raise ValueError("reasons must use CODE[,COMPONENT][=DETAIL]")
    try:
        code = RejectionCode(parts[0])
        component = QualityComponent(parts[1]) if len(parts) == 2 else None
    except ValueError as exc:
        raise ValueError(f"invalid structured rejection reason '{value}'") from exc
    return RejectionReason(
        code=code,
        component=component,
        detail=detail if has_detail else None,
    )


def _datetime(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("timestamp must be ISO 8601") from exc
    if parsed.tzinfo is None:
        raise argparse.ArgumentTypeError("timestamp must include a timezone")
    return parsed


def _print_json(payload: object) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True))


if __name__ == "__main__":
    raise SystemExit(main())
