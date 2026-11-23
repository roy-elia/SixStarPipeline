"""Refresh rights-cleared source-profile health using free local discovery."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from config import get_settings
from models import Platform
from services.candidate_queue import CandidateQueue
from services.rights_ledger import RightsLedger
from services.scraper import ScraperService, TikTokProfileDiscoveryError
from services.source_quality import source_content_score
from services.source_registry import HOST_FAILURE_REASON_CODES, SourceRegistry
from services.telegram import default_scheduler_notifier


EXIT_NO_ACTIVE_SOURCES = 23
# A handle that has been renamed, deleted or made private fails this way every
# probe. Three consecutive failures separates that from a transient provider
# blip, and matches the threshold prospect refresh already uses.
HANDLE_DRIFT_FAILURE_THRESHOLD = 3
HANDLE_DRIFT_REASON_CODES = frozenset({"profile_empty", "profile_restricted"})
#: "No profile data" is what a wrong handle returns, but also what TikTok's bot
#: check returns to a blocked host. It only points at the handle when another
#: profile listed fine in the same run, proving the host was not blocked.
HOST_DEPENDENT_DRIFT_REASON_CODES = frozenset({"provider_blocked"})


def _handle_drift_accounts(
    health: Sequence[object],
    probed: Sequence[str],
    reachable: Sequence[str] = (),
) -> list[tuple[str, str]]:
    """Return accounts whose probe just crossed the handle-drift threshold.

    Alerting on the crossing rather than on the state fires exactly once per
    drift event: the next probe leaves the counter above the threshold. That is
    the same anti-alert-fatigue shape the OAuth health verdict uses.
    """

    probed_accounts = {account.casefold() for account in probed}
    reachable_accounts = {account.casefold() for account in reachable}
    drifted: list[tuple[str, str]] = []
    for item in health:
        reason = getattr(item, "reason_code", None)
        if reason in HOST_DEPENDENT_DRIFT_REASON_CODES:
            if not reachable_accounts - {item.account.casefold()}:
                continue
        elif reason not in HANDLE_DRIFT_REASON_CODES:
            continue
        if not getattr(item, "enabled", False):
            continue
        if getattr(item, "consecutive_failures", 0) != HANDLE_DRIFT_FAILURE_THRESHOLD:
            continue
        if item.account.casefold() not in probed_accounts:
            continue
        drifted.append((item.account, str(reason)))
    return sorted(drifted)


def _count_outcomes(outcomes: dict[str, str]) -> dict[str, int]:
    """Count this cycle's probe results by outcome code."""

    counts: dict[str, int] = {}
    for outcome in outcomes.values():
        counts[outcome] = counts.get(outcome, 0) + 1
    return dict(sorted(counts.items()))


def _failure_reason_code(exc: Exception) -> str:
    """Reduce probe failures to non-sensitive, stable operational codes."""

    if isinstance(exc, TikTokProfileDiscoveryError):
        return exc.reason_code
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return "probe_timeout"
    return "provider_unavailable"


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Probe configured source profiles and update the private registry."
    )
    parser.add_argument(
        "--source",
        required=True,
        choices=(Platform.TIKTOK.value, Platform.YOUTUBE_SHORTS.value),
    )
    parser.add_argument(
        "--destination",
        required=True,
        choices=(Platform.TIKTOK.value, Platform.YOUTUBE_SHORTS.value),
    )
    parser.add_argument("--accounts", nargs="+", required=True)
    parser.add_argument("--runs-dir", type=Path, default=Path("runs"))
    return parser.parse_args(argv)


async def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    settings = get_settings()
    if not settings.source_registry_enabled:
        print(json.dumps({"source_health": "disabled"}, sort_keys=True))
        return 0

    source = Platform(args.source)
    destination = Platform(args.destination)
    if source != Platform.TIKTOK:
        raise ValueError("source health automation currently supports TikTok profiles")
    if not settings.uses_local_tiktok_discovery(source):
        raise ValueError("source health probes require free local TikTok discovery")

    runs_dir = args.runs_dir.expanduser().resolve()
    registry = SourceRegistry(settings, runs_dir=runs_dir)
    rights = RightsLedger(settings.rights_ledger_path)
    authorized: list[str] = []
    rejected: list[str] = []
    for raw_account in args.accounts:
        account = SourceRegistry.normalize_account(raw_account)
        grant = rights.active_grant_for(
            source_account=account,
            source_platform=source,
            destination_platform=destination,
            destination_territory=settings.destination_territory,
        )
        if grant is None or account not in settings.approved_source_accounts:
            rejected.append(account)
            continue
        authorized.append(account)
    if rejected:
        raise ValueError(
            "source registry rejected accounts without approved active rights: "
            + ", ".join(sorted(set(rejected)))
        )
    registry.register_many(
        authorized,
        source_platform=source,
        destination_platform=destination,
    )
    due = registry.due_accounts(
        source_platform=source,
        destination_platform=destination,
        probe_interval_seconds=settings.source_registry_probe_interval_seconds,
    )
    queue = CandidateQueue(settings, runs_dir=runs_dir)
    queue.prune_expired()
    queue_starved = (
        queue.queued_count(destination)
        < settings.candidate_queue_target_depth
    )
    starvation_accounts: list[str] = []
    if queue_starved:
        starvation_accounts = registry.starvation_probe_accounts(
            source_platform=source,
            destination_platform=destination,
            minimum_interval_seconds=(
                settings.source_registry_starvation_probe_interval_seconds
            ),
            limit=settings.source_registry_starvation_probe_limit,
        )
        due = list(dict.fromkeys([*due, *starvation_accounts]))
    semaphore = asyncio.Semaphore(settings.tiktok_local_discovery_concurrency)

    reachable: list[str] = []
    # What this cycle's probes returned, per account. reason_counts below is
    # the standing state of every enabled source, which hides whether a block
    # happened now or days ago.
    outcomes: dict[str, str] = {}
    async with ScraperService(settings=settings) as scraper:
        async def probe(account: str) -> None:
            async with semaphore:
                try:
                    videos = await scraper.fetch_recent_videos(account, source)
                except Exception as exc:  # noqa: BLE001 - health stores type only
                    registry.record_failure(
                        account,
                        source_platform=source,
                        destination_platform=destination,
                        error_type=_failure_reason_code(exc),
                    )
                    outcomes[account] = _failure_reason_code(exc)
                    return
                reachable.append(account)
                outcomes[account] = "listed"
                tennis_count = sum(
                    1 for video in videos if source_content_score(video) > 0
                )
                registry.record_success(
                    account,
                    source_platform=source,
                    destination_platform=destination,
                    candidate_count=len(videos),
                    tennis_candidate_count=tennis_count,
                    max_view_count=max(
                        (video.view_count for video in videos),
                        default=0,
                    ),
                )

        await asyncio.gather(*(probe(account) for account in due))

    active = registry.active_accounts(
        source_platform=source,
        destination_platform=destination,
        now=datetime.now(timezone.utc),
    )
    health = registry.list_health(
        source_platform=source,
        destination_platform=destination,
    )
    enabled_health = [item for item in health if item.enabled]
    drifted = _handle_drift_accounts(health, due, reachable)
    if drifted:
        # A renamed or emptied handle is silent otherwise: the account stays
        # configured and quarantined, and the route just runs on fewer sources
        # until somebody investigates by hand.
        notifier = default_scheduler_notifier(settings)
        try:
            notifier(
                "error",
                "Source handle(s) unreachable for "
                f"{HANDLE_DRIFT_FAILURE_THRESHOLD} consecutive probes: "
                + ", ".join(f"{account} ({reason})" for account, reason in drifted)
                + ". Check whether the account was renamed, emptied or made "
                "private.",
            )
        except Exception as exc:  # noqa: BLE001 - the probes already ran
            # The health state is recorded either way. A Telegram fault must not
            # turn a finished refresh into "refresh failed, discovery skipped".
            print(
                f"Source handle drift alert was not sent: {exc.__class__.__name__}",
                file=sys.stderr,
            )
    counts: dict[str, int] = {}
    reason_counts: dict[str, int] = {}
    for item in enabled_health:
        counts[item.health_state] = counts.get(item.health_state, 0) + 1
        if item.reason_code is not None:
            reason_counts[item.reason_code] = (
                reason_counts.get(item.reason_code, 0) + 1
            )
    print(
        json.dumps(
            {
                "source_health": "completed",
                "probed": len(due),
                "probe_outcomes": _count_outcomes(outcomes),
                "blocked_accounts": sorted(
                    account
                    for account, outcome in outcomes.items()
                    if outcome in HOST_FAILURE_REASON_CODES
                ),
                "queue_starved": queue_starved,
                "starvation_recovery_probes": len(starvation_accounts),
                "active_accounts": active,
                "health_counts": counts,
                "reason_counts": reason_counts,
                "disabled_sources": len(health) - len(enabled_health),
                "handle_drift": [account for account, _reason in drifted],
            },
            sort_keys=True,
        )
    )
    return 0 if active else EXIT_NO_ACTIVE_SOURCES


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
