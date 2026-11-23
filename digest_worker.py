"""Render the weekly digest, and send it to Telegram only when asked."""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from config import get_settings
from scheduler import AlreadyRunningError, single_instance_lock
from services.digest_html import render_html
from services.digest_report import build_deep_report
from services.telegram import send_document, send_operational_alert
from services.weekly_digest import build_digest


DEFAULT_LOCK_PATH = Path("runs/digest_worker.lock")
REPORT_DIR = Path("runs")


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Render the weekly performance and niche digest.",
    )
    parser.add_argument(
        "--send",
        action="store_true",
        help="Also send the digest to the configured Telegram chat.",
    )
    parser.add_argument("--lock-path", type=Path, default=DEFAULT_LOCK_PATH)
    return parser.parse_args(argv)


async def run(args: argparse.Namespace) -> int:
    settings = get_settings()
    # Built once, up front: build_digest needs the deep report for its own
    # actions section whether or not this run sends, and the attachment
    # (built only on the send path) must describe the same instant as the
    # summary rather than a fresh ledger read taken after the Telegram
    # round-trip.
    instant = datetime.now(timezone.utc)
    deep = build_deep_report(settings, now=instant)
    report = build_digest(settings, now=instant, deep_report=deep)
    message = report.as_message()
    print(message)
    if not args.send:
        # Printing is the default because a digest is a message to a human, and
        # sending one is not something to do as a side effect of rendering it.
        print("\n(not sent; pass --send to deliver to Telegram)", file=sys.stderr)
        return 0
    await send_operational_alert(message, settings=settings)
    report_path = REPORT_DIR / f"weekly-digest-{deep.period_end:%Y-%m-%d}.html"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(render_html(deep), encoding="utf-8")
    report_path.chmod(0o600)
    try:
        await send_document(
            report_path,
            caption=f"Full report, {deep.period_start} to {deep.period_end}",
            settings=settings,
        )
    except Exception as exc:  # noqa: BLE001 - the summary already landed
        # The digest is delivered at this point. A transport fault on the
        # attachment is worth reporting, not worth failing the run over.
        print(f"\n(report not attached: {type(exc).__name__})", file=sys.stderr)
    print("\n(sent)", file=sys.stderr)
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
