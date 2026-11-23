"""Measure public TikTok source prospects without authorizing anything.

Metadata only, one handle at a time, through the pipeline's own cached yt-dlp
profile discovery. For each handle it reports how many recent clips are about
tennis, view statistics, posting cadence, and how many clips would clear
several view floors. It never reads or writes the source registry, rights
ledger or ``.env`` accounts, and a good measurement is not permission to use a
source: onboarding and grants stay with the owner.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from config import Settings, get_settings
from models import Platform, SourceVideoAsset
from services.scraper import ScraperService, TikTokProfileDiscoveryError
from services.source_quality import source_content_score, source_looks_preedited

DEFAULT_VIEW_FLOORS = (5_000, 15_000, 50_000)
MAX_ACCOUNTS = 40


def measure_videos(
    videos: Sequence[SourceVideoAsset],
    *,
    floors: Sequence[int] = DEFAULT_VIEW_FLOORS,
    now: datetime | None = None,
) -> dict[str, object]:
    """Summarize one profile listing; counts and statistics only, no titles."""

    instant = now or datetime.now(timezone.utc)
    tennis = [video for video in videos if source_content_score(video) > 0]
    views = sorted(video.view_count for video in videos)
    stamps = sorted(
        video.published_at for video in videos if video.published_at is not None
    )
    gaps = [
        (later - earlier).total_seconds() / 86_400
        for earlier, later in zip(stamps, stamps[1:])
    ]
    newest_age_days = (
        round((instant - stamps[-1]).total_seconds() / 86_400, 1) if stamps else None
    )
    return {
        "clips_seen": len(videos),
        "tennis_clips": len(tennis),
        "preedited_title_clips": sum(
            1 for video in videos if source_looks_preedited(video)
        ),
        "views_median": int(statistics.median(views)) if views else 0,
        "views_max": views[-1] if views else 0,
        "clips_over_floor": {
            str(floor): sum(1 for video in tennis if video.view_count >= floor)
            for floor in floors
        },
        "dated_clips": len(stamps),
        "newest_upload_age_days": newest_age_days,
        "median_gap_days": round(statistics.median(gaps), 1) if gaps else None,
    }


async def scout_accounts(
    accounts: Sequence[str],
    *,
    settings: Settings,
    floors: Sequence[int] = DEFAULT_VIEW_FLOORS,
    spacing_seconds: float = 20.0,
) -> list[dict[str, object]]:
    """Probe handles sequentially so TikTok does not throttle a burst."""

    handles = list(dict.fromkeys(item.strip().lstrip("@").casefold() for item in accounts))
    if not handles:
        raise ValueError("at least one account is required")
    if len(handles) > MAX_ACCOUNTS:
        raise ValueError(f"at most {MAX_ACCOUNTS} accounts per run")
    if not settings.uses_local_tiktok_discovery(Platform.TIKTOK):
        raise ValueError("scouting requires free local TikTok discovery")
    results: list[dict[str, object]] = []
    async with ScraperService(settings=settings) as scraper:
        for index, handle in enumerate(handles):
            if index and spacing_seconds > 0:
                await asyncio.sleep(spacing_seconds)
            entry: dict[str, object] = {
                "account": handle,
                "secuid_configured": handle in settings.tiktok_account_sec_uids,
            }
            try:
                videos = await scraper.fetch_recent_videos(handle, Platform.TIKTOK)
            except ValueError as exc:
                entry.update(state="invalid_handle", reason=str(exc)[:120])
            except Exception as exc:  # noqa: BLE001 - stable codes only
                entry.update(
                    state="unavailable",
                    reason=(
                        exc.reason_code
                        if isinstance(exc, TikTokProfileDiscoveryError)
                        else "provider_unavailable"
                    ),
                )
            else:
                entry.update(state="measured", **measure_videos(videos, floors=floors))
            results.append(entry)
    return results


def render_markdown(results: Sequence[dict[str, object]]) -> str:
    """Render the table the analyst step and the owner read."""

    lines = [
        "| Handle | State | Clips | Tennis | Median views | Max views | Newest (days) | Gap (days) | Tennis clips over each floor |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for item in results:
        if item["state"] != "measured":
            lines.append(
                f"| {item['account']} | {item['state']} ({item.get('reason', '')}) |  |  |  |  |  |  |  |"
            )
            continue
        floors = ", ".join(
            f">={int(k):,}: {v}" for k, v in dict(item["clips_over_floor"]).items()
        )
        lines.append(
            f"| {item['account']} | measured | {item['clips_seen']} | {item['tennis_clips']} "
            f"| {item['views_median']:,} | {item['views_max']:,} "
            f"| {item['newest_upload_age_days']} | {item['median_gap_days']} | {floors} |"
        )
    return "\n".join(lines) + "\n"


def _read_handles(path: Path) -> list[str]:
    return [
        line.split("#", 1)[0].strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.split("#", 1)[0].strip()
    ]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--accounts", nargs="*", default=[])
    parser.add_argument("--accounts-file", type=Path, help="one handle per line")
    parser.add_argument(
        "--floors", nargs="+", type=int, default=list(DEFAULT_VIEW_FLOORS)
    )
    parser.add_argument("--spacing-seconds", type=float, default=20.0)
    parser.add_argument("--output-dir", type=Path, default=Path("runs/scout"))
    args = parser.parse_args(argv)
    accounts = list(args.accounts)
    if args.accounts_file is not None:
        accounts += _read_handles(args.accounts_file)
    try:
        results = asyncio.run(
            scout_accounts(
                accounts,
                settings=get_settings(),
                floors=args.floors,
                spacing_seconds=args.spacing_seconds,
            )
        )
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, sort_keys=True))
        return 2
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    args.output_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    report = args.output_dir / f"measure-{stamp}.json"
    report.write_text(
        json.dumps({"generated_at": stamp, "results": results}, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    report.chmod(0o600)
    print(render_markdown(results))
    print(f"report: {report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
