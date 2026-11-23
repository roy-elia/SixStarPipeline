"""CLI runner for starting the Alcaraz Attack LangGraph workflow."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any, AsyncIterator, Sequence
from uuid import uuid4

os.environ["LANGGRAPH_STRICT_MSGPACK"] = "true"

from graph import build_graph, SCOUT_NO_CANDIDATES_LOG
from scheduler import (
    EXIT_BUDGET_EXHAUSTED,
    EXIT_PIPELINE_ERROR,
    DISCOVERY_REASONS_FILENAME,
    EXIT_PIPELINE_NO_SUITABLE_VIDEO,
)
from config import get_settings
from models import (
    DiscoveryMode,
    PipelineRoute,
    PipelineStage,
    PipelineState,
    Platform,
)
from services.audit import AuditService, active_pipeline_thread_ids
from services.checkpoint_security import private_sqlite_checkpointer
from services.candidate_queue import CandidateQueue
from services.cache_maintenance import (
    CacheMaintenanceService,
    render_scratch_roots,
)
from services.discovery_diagnostics import (
    classify_discovery_failure_logs,
    count_discovery_failure_reasons,
)
from services.discovery_funnel import DiscoveryFunnelLedger
from services.api_spend import set_current_run_id
from services.run_budget import (
    BudgetAmounts,
    BudgetExceeded,
    DailyCeilings,
    Reservation,
    RunBudget,
)
from services.telegram_review_registry import TelegramReviewRegistry
from services.preflight import PreflightService
from services.reviewer_feedback import sanitize_feedback_text


DEFAULT_CHECKPOINT_DB = Path(".langgraph_checkpoints.sqlite")
DEFAULT_RUNS_DIR = Path("runs")
DEFAULT_TIKTOK_SEARCH_QUERIES = [
    "tennis point of the match full rally",
    "tennis match point full point",
    "tennis hot shot winner crowd",
    "Alcaraz Sinner rally winner",
    "tennis diving winner reaction",
]
# The LaunchAgents name source accounts in TikTok terms, because that is the
# route most of them came from. These are the same creators' YouTube channels,
# which are not the same strings: example_creator_a is a live TikTok handle and a 404
# on YouTube. Handle drift is per platform - example_creator_b is dead on TikTok and is
# the live YouTube channel - so the mapping only applies to YouTube discovery.
YOUTUBE_PROFILE_ALIASES = {
    "alcaraz aep": "example_creator_b",
    "example_creator_a": "example_creator_b",
    "example_creator_i": "example_creator_b",
    "sinner aep": "example_creator_d",
    "example_creator_j": "example_creator_d",
}


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse runner CLI arguments."""

    parser = argparse.ArgumentParser(description="Start the video pipeline graph.")
    parser.add_argument(
        "--accounts",
        nargs="+",
        default=[],
        help=(
            "Target source account usernames. TikTok accounts use profile discovery; "
            "comma-separated values are also accepted."
        ),
    )
    parser.add_argument(
        "--backup-accounts",
        nargs="*",
        default=[],
        help=(
            "Second-tier source accounts used only when --accounts produce no "
            "publishable candidate, tried in the same cycle. Comma-separated "
            "values are also accepted."
        ),
    )
    parser.add_argument(
        "--broad-youtube-search",
        action="store_true",
        help=(
            "Search YouTube Shorts without named profiles. Requires "
            "YOUTUBE_SEARCH_PRIMARY_ENABLED=true."
        ),
    )
    parser.add_argument(
        "--discovery-mode",
        choices=[mode.value for mode in DiscoveryMode],
        default=None,
        help="Profile discovery or TikTok tennis search. Defaults from the route.",
    )
    parser.add_argument(
        "--queries",
        nargs="+",
        default=[],
        help="TikTok search queries. Curated tennis-moment queries are used by default.",
    )
    parser.add_argument(
        "--route",
        choices=[route.value for route in PipelineRoute],
        default=PipelineRoute.YOUTUBE_TO_TIKTOK.value,
        help=(
            "Cross-posting route. Defaults to youtube_to_tiktok for AEP YouTube "
            "sources published to TikTok."
        ),
    )
    parser.add_argument(
        "--source-platform",
        choices=[platform.value for platform in Platform],
        default=None,
        help="Override the route's source discovery platform.",
    )
    parser.add_argument(
        "--destination-platform",
        choices=[platform.value for platform in Platform],
        default=None,
        help="Override the route's publishing destination platform.",
    )
    parser.add_argument(
        "--platform",
        choices=[platform.value for platform in Platform],
        default=None,
        help="Deprecated alias for --destination-platform.",
    )
    parser.add_argument(
        "--thread-id",
        default=None,
        help="LangGraph thread ID. Defaults to a generated UUID.",
    )
    parser.add_argument(
        "--checkpoint-db",
        default=str(DEFAULT_CHECKPOINT_DB),
        help="SQLite checkpoint path shared with approval_worker.py.",
    )
    parser.add_argument(
        "--runs-dir",
        default=str(DEFAULT_RUNS_DIR),
        help="Directory for small run metadata JSON files.",
    )
    parser.add_argument(
        "--preflight-only",
        action="store_true",
        help=(
            "Validate the selected route and dependencies, then exit before any "
            "discovery, rendering, approval, or publishing work."
        ),
    )
    return parser.parse_args(argv)


def _discovery_request_count(
    settings,
    discovery_targets: list[str],
    *,
    source_platform: Platform,
) -> int:
    """Return the provider requests one discovery pass over this tier issues.

    Local yt-dlp discovery and the Apify actor each cover a whole tier in a
    single charge-capped run; the generic provider is queried once per account.
    """

    local_youtube = settings.uses_local_youtube_discovery(source_platform)
    if local_youtube or settings.scraper_provider == "apify":
        return 1
    return max(1, len(discovery_targets))


def _required_budget_amounts(
    settings,
    discovery_targets: list[str],
    *,
    source_platform: Platform,
    backup_targets: list[str] | None = None,
) -> BudgetAmounts:
    """Return the exact worst-case resources used by one pipeline invocation.

    A configured backup tier is a SECOND ``fetch_recent_profiles`` call inside
    the same cycle, and ScraperService starts one charge-capped Actor run per
    call. Appending backup names to the primary list is not enough: the local
    and Apify branches pin the count at one request per pass regardless of how
    many accounts they cover, so the second pass has to be reserved as its own
    pass or the daily scraper ceilings stop being real ceilings. Renders and
    publish attempts are per-cycle, not per-pass, so they are counted once.
    """

    request_count = _discovery_request_count(
        settings,
        discovery_targets,
        source_platform=source_platform,
    )
    if backup_targets:
        request_count += _discovery_request_count(
            settings,
            backup_targets,
            source_platform=source_platform,
        )
    paid_discovery = settings.discovery_may_use_paid_provider(source_platform)
    return BudgetAmounts(
        # Decimal arithmetic avoids float drift that the ledger's 6-decimal cap rejects.
        scraper_usd=(
            Decimal(str(settings.apify_max_total_charge_usd)) * request_count
            if paid_discovery
            else Decimal("0")
        ),
        scraper_runs=request_count,
        renders=0 if settings.use_mock_renderer else 1,
        publish_attempts=0,
    )


def _acquire_run_budget(
    settings,
    discovery_targets: list[str],
    *,
    source_platform: Platform,
    backup_targets: list[str] | None = None,
) -> tuple[RunBudget | None, Reservation | None]:
    if not settings.run_budget_enabled or settings.use_mock_scraper:
        return None, None
    ceilings = DailyCeilings(
        scraper_usd=settings.run_budget_max_daily_scraper_usd,
        scraper_runs=settings.run_budget_max_daily_scraper_runs,
        renders=settings.run_budget_max_daily_renders,
        publish_attempts=settings.run_budget_max_daily_publish_attempts,
    )
    budget = RunBudget(settings.run_budget_path, ceilings)
    amounts = _required_budget_amounts(
        settings,
        discovery_targets,
        source_platform=source_platform,
        backup_targets=backup_targets,
    )
    try:
        return budget, budget.reserve(amounts)
    except BudgetExceeded:
        return budget, None


def _backup_pass_budget_amounts(
    settings,
    *,
    source_platform: Platform,
    backup_targets: list[str] | None,
) -> BudgetAmounts:
    """Return only the discovery share the backup tier added to a reservation."""

    if not backup_targets:
        return BudgetAmounts(scraper_usd=Decimal("0"), scraper_runs=0, renders=0)
    request_count = _discovery_request_count(
        settings,
        backup_targets,
        source_platform=source_platform,
    )
    paid_discovery = settings.discovery_may_use_paid_provider(source_platform)
    return BudgetAmounts(
        scraper_usd=(
            Decimal(str(settings.apify_max_total_charge_usd)) * request_count
            if paid_discovery
            else Decimal("0")
        ),
        scraper_runs=request_count,
        renders=0,
        publish_attempts=0,
    )


def _actual_budget_amounts(
    reserved: BudgetAmounts,
    result: dict[str, Any],
    *,
    backup_amounts: BudgetAmounts | None = None,
) -> BudgetAmounts:
    """Reduce a worst-case reservation to resources proven to have run."""

    # Absent or unknown discovery spend commits the full reservation: only an
    # explicit "no paid request was issued" from the graph releases it.
    paid_scrape_started = result.get("paid_scrape_started") is not False
    scraper_usd = reserved.scraper_usd if paid_scrape_started else Decimal("0")
    scraper_runs = reserved.scraper_runs if paid_scrape_started else 0
    if paid_scrape_started and backup_amounts is not None:
        # Same rule one level down: the backup pass's share is released only on
        # an explicit "the backup tier was not scraped" from the graph. Silence
        # commits it.
        if result.get("backup_scrape_started") is False:
            scraper_usd -= backup_amounts.scraper_usd
            scraper_runs -= backup_amounts.scraper_runs
    # A render is charged for the file it produced, not for having been
    # attempted. The graph sets render_output on failure too - the same dict with
    # output_path None - so testing the object's presence billed the ceiling for
    # renders nobody got: on 2026-08-17 three failures filled a ten-render day
    # with nothing published, and both agents then skipped every remaining cycle
    # as budget_exhausted. A lost render already costs the whole expensive part
    # of a cycle; it should not also cost the rest of the day.
    render_output = result.get("render_output") or {}
    rendered = bool(render_output.get("output_path"))
    return BudgetAmounts(
        scraper_usd=max(scraper_usd, Decimal("0")),
        scraper_runs=max(scraper_runs, 0),
        renders=reserved.renders if rendered else 0,
        publish_attempts=reserved.publish_attempts,
    )


def _bootstrap_oauth_token_store() -> None:
    """Seed the private OAuth token store from env once, without logging secrets.

    run_pipeline reaches preflight (which checks provider token readiness) before
    approval_worker runs, so the store must be seeded here too or the first live
    refresh-enabled run fails preflight with an empty store.
    """

    settings = get_settings()
    if not settings.oauth_refresh_enabled or settings.use_mock_publisher:
        return
    from services.oauth_tokens import (
        OAuthTokenStore,
        bootstrap_tokens_from_environment,
    )

    bootstrap_tokens_from_environment(OAuthTokenStore(settings.oauth_token_store_path))


def _startup_maintenance(
    audit: AuditService,
    settings,
    *,
    runs_dir: Path,
    temp_dirs: Sequence[Path] | None = None,
) -> dict[str, int]:
    """Reclaim expired run, cache, render and log storage before a run starts.

    Rendered MP4s are the only artefacts large enough to fill the disk, and they
    are swept on their own short retention rather than the audit trail's.

    ``temp_dirs`` is the one thing here that names directories outside the run
    tree, so it is passed in rather than resolved: only main() decides to touch
    the machine, and every caller below - including a test - sweeps nothing
    unless it asks to.
    """

    cache = CacheMaintenanceService(settings=settings)
    active_threads = active_pipeline_thread_ids()
    if active_threads is not None and settings.candidate_queue_enabled:
        # An approved render can wait in the publication queue longer than the
        # audit stale-run grace period. It has no live process while queued, but
        # its checkpoint and render are still active pipeline state.
        active_threads = frozenset(
            set(active_threads)
            | CandidateQueue(settings, runs_dir=runs_dir).active_thread_ids()
        )
    stale_runs_reconciled = (
        audit.reconcile_stale_runs(active_thread_ids=active_threads)
        if active_threads is not None
        else 0
    )
    review_registry = TelegramReviewRegistry(
        runs_dir / settings.telegram_review_registry_path.name
    )
    stale_reviews_reconciled = review_registry.reconcile_terminal_threads(
        audit.terminal_run_stages()
    )
    return {
        "stale_runs_reconciled": stale_runs_reconciled,
        "stale_reviews_reconciled": stale_reviews_reconciled,
        "expired_run_directories": audit.prune_expired_runs(),
        "rotated_worker_logs": audit.rotate_worker_logs(),
        **cache.prune_expired(),
        **cache.prune_expired_media(runs_dir=runs_dir, temp_dirs=temp_dirs),
    }


async def main(argv: Sequence[str] | None = None) -> int:
    """Start the graph and stop cleanly when it reaches the approval interrupt."""

    args = parse_args(argv)
    # A scheduler stop signals this whole process group. Converting SIGTERM into
    # KeyboardInterrupt lets the budget reservation below reach its commit
    # instead of leaking a reserved render slot for the rest of the day.
    signal.signal(signal.SIGTERM, _raise_keyboard_interrupt)
    thread_id = args.thread_id or uuid4().hex
    checkpoint_db = Path(args.checkpoint_db)
    runs_dir = _project_path(Path(args.runs_dir))
    os.environ["AUDIT_RUNS_DIR"] = str(runs_dir)
    os.environ["PUBLISH_LEDGER_PATH"] = str(runs_dir / "publish_ledger.sqlite")
    os.environ["RIGHTS_LEDGER_PATH"] = str(runs_dir / "rights_ledger.sqlite")
    os.environ["QUALITY_BENCHMARK_PATH"] = str(runs_dir / "quality_reviews.sqlite")
    os.environ["REVIEWER_FEEDBACK_PATH"] = str(
        runs_dir / "reviewer_feedback.sqlite"
    )
    os.environ["RUN_BUDGET_PATH"] = str(runs_dir / "run_budget.sqlite")
    get_settings.cache_clear()
    source_platform, destination_platform = _resolve_platforms(args)
    discovery_mode, discovery_targets = _resolve_discovery_targets(
        args,
        source_platform=source_platform,
    )
    backup_targets = _resolve_backup_accounts(
        args,
        source_platform=source_platform,
        discovery_mode=discovery_mode,
        discovery_targets=discovery_targets,
    )
    initial_state = PipelineState(
        source_platform=source_platform,
        discovery_mode=discovery_mode,
        destination_platform=destination_platform,
        target_accounts=discovery_targets,
        backup_accounts=backup_targets,
    )
    config = _thread_config(thread_id)
    settings = get_settings()
    _bootstrap_oauth_token_store()
    if args.preflight_only:
        return await _run_preflight_only(settings, initial_state, route=args.route)
    audit = AuditService(settings=settings, runs_dir=runs_dir)
    maintenance = _startup_maintenance(
        audit,
        settings,
        runs_dir=runs_dir,
        temp_dirs=render_scratch_roots(),
    )
    audit.record_event(
        thread_id=thread_id,
        event_type="pipeline_started",
        stage=PipelineStage.DISCOVERY.value,
        payload={
            "target_platform": destination_platform.value,
            "route": args.route,
            "source_platform": source_platform.value,
            "destination_platform": destination_platform.value,
            "discovery_mode": discovery_mode.value,
            "discovery_targets": discovery_targets,
            "backup_discovery_targets": backup_targets,
            "checkpoint_db": str(checkpoint_db),
            "maintenance": maintenance,
        },
        state=initial_state,
    )

    # Every Claude call in this run is charged against one per-run ceiling.
    set_current_run_id(thread_id)

    # The backup tier can issue its own profile request inside the same cycle,
    # so it is reserved as a second discovery pass rather than spent outside the
    # reservation. Settlement refunds it when the graph never reached it.
    budget, reservation = _acquire_run_budget(
        settings,
        discovery_targets,
        source_platform=source_platform,
        backup_targets=backup_targets,
    )
    if budget is not None and reservation is None:
        audit.record_event(thread_id=thread_id, event_type="run_budget_exhausted",
            stage=PipelineStage.DISCOVERY.value,
            payload={"budget_path": str(settings.run_budget_path)}, state=initial_state)
        print(json.dumps({"thread_id": thread_id, "run_budget_exhausted": True}, indent=2))
        return EXIT_BUDGET_EXHAUSTED
    result: dict[str, Any] | None = None
    try:
        async with _sqlite_checkpointer(checkpoint_db) as checkpointer:
            app = build_graph(checkpointer=checkpointer)
            result = await app.ainvoke(initial_state.model_dump(mode="json"), config=config)
    finally:
        if budget is not None and reservation is not None:
            actual = (
                # A crashed or terminated run produced no render output, so
                # the same "charge only what ran" rule applies to it as to a
                # completed one. Charging the worst case here would spend the
                # day's render ceiling on runs that never rendered anything.
                _actual_budget_amounts(reservation.amounts, {})
                if result is None
                else _actual_budget_amounts(
                    reservation.amounts,
                    result,
                    backup_amounts=_backup_pass_budget_amounts(
                        settings,
                        source_platform=source_platform,
                        # Settle against the tier that could actually be
                        # scraped. Preflight drops backups whose grant lapsed
                        # and writes the survivors back into state, so the
                        # configured list would refund a share for accounts the
                        # run was never able to reach.
                        backup_targets=list(
                            result.get("backup_accounts") or backup_targets
                        ),
                    ),
                )
            )
            budget.commit(reservation.reservation_id, actual)

    if result is None:  # pragma: no cover - exceptions from ainvoke propagate first
        raise RuntimeError("pipeline completed without a graph result")

    run_metadata = {
        "thread_id": thread_id,
        "checkpoint_db": str(checkpoint_db),
        "route": args.route,
        "source_platform": source_platform.value,
        "destination_platform": destination_platform.value,
        "discovery_mode": discovery_mode.value,
        "discovery_targets": discovery_targets,
        "backup_discovery_targets": backup_targets,
        "interrupted": "__interrupt__" in result,
        "interrupt": _interrupt_payload(result),
    }
    if (
        not run_metadata["interrupted"]
        and str(result.get("current_stage", "")) == PipelineStage.FAILED.value
    ):
        run_metadata["failure_reason_codes"] = list(
            classify_discovery_failure_logs(result.get("logs") or [])
        )
    exit_code = _terminal_exit_code(bool(run_metadata["interrupted"]), result)
    run_metadata["exit_code"] = exit_code
    terminal_failure = _terminal_failure(result, exit_code=exit_code)
    if terminal_failure is not None:
        run_metadata["terminal_failure"] = terminal_failure
    audit.write_run_metadata(thread_id, run_metadata)
    if run_metadata["interrupted"]:
        audit.record_event(
            thread_id=thread_id,
            event_type="approval_interrupted",
            stage=PipelineStage.AWAITING_APPROVAL.value,
            payload=run_metadata["interrupt"],
            state=_state_payload_from_graph_result(result),
        )
    else:
        audit.record_event(
            thread_id=thread_id,
            event_type="pipeline_completed",
            stage=str(result.get("current_stage", "")),
            payload={"completed_without_interrupt": True},
            state=_state_payload_from_graph_result(result),
        )

    print(json.dumps(run_metadata, indent=2, default=str))
    if run_metadata["interrupted"]:
        print(
            "\nGraph is paused for human approval. Resume it with:\n"
            f"python approval_worker.py --thread-id {thread_id} "
            f"--checkpoint-db {checkpoint_db} --runs-dir {runs_dir}"
        )
    _record_discovery_reasons(
        runs_dir,
        exit_code,
        result,
        thread_id=thread_id,
        route=str(args.route),
    )
    _record_discovery_funnel(settings, runs_dir, str(args.route), exit_code, result)
    return exit_code


async def _run_preflight_only(
    settings: Any,
    state: PipelineState,
    *,
    route: str,
) -> int:
    """Run dependency and route checks without starting the LangGraph graph."""

    payload: dict[str, Any] = {
        "preflight_only": True,
        "route": route,
        "source_platform": state.source_platform.value,
        "destination_platform": state.destination_platform.value,
        "discovery_mode": state.discovery_mode.value,
        "discovery_targets": state.target_accounts,
        "backup_discovery_targets": state.backup_accounts,
    }
    try:
        async with PreflightService(settings=settings) as preflight:
            checks = await preflight.validate(state)
    except Exception as exc:  # noqa: BLE001 - return a safe CLI diagnostic
        print(
            json.dumps(
                {
                    **payload,
                    "ready": False,
                    "error": f"{exc.__class__.__name__}: {str(exc)[:500]}",
                },
                indent=2,
            )
        )
        return EXIT_PIPELINE_ERROR

    print(json.dumps({**payload, "ready": True, "checks": checks}, indent=2))
    return 0


@asynccontextmanager
async def _sqlite_checkpointer(checkpoint_db: Path) -> AsyncIterator[Any]:
    """Create a persistent async SQLite checkpointer for cross-process resume."""

    if os.environ.get("LANGGRAPH_STRICT_MSGPACK") != "true":
        raise RuntimeError("strict LangGraph checkpoint deserialization is required")
    async with private_sqlite_checkpointer(checkpoint_db) as checkpointer:
        yield checkpointer


def _normalize_accounts(raw_accounts: list[str]) -> list[str]:
    accounts: list[str] = []
    for raw_account in raw_accounts:
        accounts.extend(
            account.strip()
            for account in raw_account.split(",")
            if account.strip()
        )
    if not accounts:
        raise ValueError("at least one target account is required")
    return accounts


def _project_path(path: Path) -> Path:
    expanded = path.expanduser()
    project_path = (
        expanded
        if expanded.is_absolute()
        else Path(__file__).resolve().parent / expanded
    )
    return project_path.resolve()


def _resolve_platforms(args: argparse.Namespace) -> tuple[Platform, Platform]:
    """Resolve source/destination platforms from route plus explicit overrides."""

    route_map = {
        PipelineRoute.YOUTUBE_TO_TIKTOK: (Platform.YOUTUBE_SHORTS, Platform.TIKTOK),
        PipelineRoute.TIKTOK_TO_YOUTUBE: (Platform.TIKTOK, Platform.YOUTUBE_SHORTS),
    }
    route = PipelineRoute(args.route)
    route_source, route_destination = route_map[route]

    source_platform = (
        Platform(args.source_platform) if args.source_platform else route_source
    )
    if (
        args.destination_platform
        and args.platform
        and args.destination_platform != args.platform
    ):
        raise ValueError(
            "--destination-platform and deprecated --platform must not disagree"
        )
    destination_arg = args.destination_platform or args.platform
    destination_platform = (
        Platform(destination_arg) if destination_arg else route_destination
    )

    if source_platform == destination_platform:
        raise ValueError("source and destination platforms must be different")
    return source_platform, destination_platform


def _resolve_discovery_targets(
    args: argparse.Namespace,
    *,
    source_platform: Platform,
) -> tuple[DiscoveryMode, list[str]]:
    """Choose profile or search discovery and normalize its bounded targets."""

    requested_mode = getattr(args, "discovery_mode", None)
    raw_accounts = list(getattr(args, "accounts", []) or [])
    mode = (
        DiscoveryMode(requested_mode)
        if requested_mode
        else (
            DiscoveryMode.PROFILES
            if source_platform == Platform.TIKTOK and raw_accounts
            else (
                DiscoveryMode.SEARCH
                if source_platform == Platform.TIKTOK
                else DiscoveryMode.PROFILES
            )
        )
    )
    if mode == DiscoveryMode.SEARCH:
        if source_platform != Platform.TIKTOK:
            raise ValueError("search discovery is currently supported only for TikTok")
        if requested_mode == DiscoveryMode.SEARCH.value and raw_accounts:
            raise ValueError(
                "--accounts cannot be combined with explicit TikTok search discovery; "
                "use --queries or omit --discovery-mode"
            )
        queries = _normalize_accounts(
            list(getattr(args, "queries", []) or DEFAULT_TIKTOK_SEARCH_QUERIES)
        )
        if len(queries) > 10 or any(len(query) > 100 for query in queries):
            raise ValueError("TikTok search accepts at most ten 100-character queries")
        return mode, queries

    if source_platform == Platform.YOUTUBE_SHORTS and getattr(
        args, "broad_youtube_search", False
    ):
        if raw_accounts:
            raise ValueError(
                "--broad-youtube-search cannot be combined with --accounts"
            )
        return DiscoveryMode.PROFILES, []

    accounts = _normalize_accounts(raw_accounts)
    return mode, _canonical_profile_names(accounts, source_platform=source_platform)


def _canonical_profile_names(
    accounts: list[str],
    *,
    source_platform: Platform,
) -> list[str]:
    """Apply the YouTube profile aliases and drop repeats, order preserved."""

    if source_platform != Platform.YOUTUBE_SHORTS:
        return accounts
    return list(
        dict.fromkeys(
            YOUTUBE_PROFILE_ALIASES.get(
                account.casefold().lstrip("@"),
                account.lstrip("@"),
            )
            for account in accounts
        )
    )


def _resolve_backup_accounts(
    args: argparse.Namespace,
    *,
    source_platform: Platform,
    discovery_mode: DiscoveryMode,
    discovery_targets: list[str],
) -> list[str]:
    """Normalize the optional second discovery tier and keep it disjoint.

    The backup tier is an escalation from the primary tier, so it is only
    meaningful for named-profile discovery that actually has primaries.
    """

    raw_backups = list(getattr(args, "backup_accounts", []) or [])
    if not raw_backups:
        return []
    if discovery_mode != DiscoveryMode.PROFILES:
        raise ValueError(
            "--backup-accounts is only supported for profile discovery"
        )
    if not discovery_targets:
        raise ValueError(
            "--backup-accounts requires primary --accounts; backups are an "
            "escalation tier, not a discovery source of their own"
        )
    backups = _canonical_profile_names(
        _normalize_accounts(raw_backups),
        source_platform=source_platform,
    )
    # Same normalisation as every other account comparison in the codebase:
    # '@Handle' and 'handle' are the same account, so they cannot straddle tiers.
    primaries = {account.strip().casefold().lstrip("@") for account in discovery_targets}
    overlapping = sorted(
        {name for name in backups if name.strip().casefold().lstrip("@") in primaries}
    )
    if overlapping:
        raise ValueError(
            "--backup-accounts cannot repeat a primary --accounts entry: "
            + ", ".join(overlapping)
        )
    return backups


def _raise_keyboard_interrupt(_signum: int, _frame: object) -> None:
    """Route a scheduler stop through the budget-commit block in ``main``."""

    raise KeyboardInterrupt


def _thread_config(thread_id: str) -> dict[str, dict[str, str]]:
    return {"configurable": {"thread_id": thread_id}}


def _interrupt_payload(result: dict[str, Any]) -> Any:
    interrupts = result.get("__interrupt__")
    if not interrupts:
        return None
    interrupt = interrupts[0]
    return getattr(interrupt, "value", interrupt)


def _state_payload_from_graph_result(result: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in result.items() if key != "__interrupt__"}


#: Reason lines kept. The scout appends one per rejected candidate, and the
#: alert only needs enough to point at the cause.
MAX_RECORDED_DISCOVERY_REASONS = 8


def _record_discovery_reasons(
    runs_dir: Path,
    exit_code: int,
    result: dict[str, Any],
    *,
    thread_id: str | None = None,
    route: str | None = None,
) -> None:
    """Persist why a run found nothing, so the alert can say more than "none".

    The scheduler runs this as a child process and sees only an exit code, so
    every empty discovery was reported as the same sentence while the actual
    reason sat in the graph's own logs. That is how a config value which
    rejected every candidate went unnoticed for eleven days: the alert said "no
    source video passed the quality gates" and the log said "local analysis
    failed (ValueError)".
    """

    if exit_code == EXIT_PIPELINE_NO_SUITABLE_VIDEO:
        reasons = [
            str(entry)
            for entry in (result.get("logs") or [])
            if "ejected" in str(entry) or "no " in str(entry).lower()
        ]
    elif exit_code == EXIT_PIPELINE_ERROR:
        # A failed run has no rejection reasons to filter for. What the
        # operator needs is the last thing it managed to say, so the tail is
        # kept verbatim rather than matched against discovery wording.
        reasons = [str(entry) for entry in (result.get("logs") or [])]
    else:
        return
    safe_reasons = [
        sanitize_feedback_text(reason, max_length=500)
        for reason in reasons[-MAX_RECORDED_DISCOVERY_REASONS:]
    ]
    payload = {
        "schema_version": 2,
        "exit_code": exit_code,
        "thread_id": thread_id,
        "route": route,
        "stage": str(result.get("current_stage") or "unknown"),
        "reasons": safe_reasons,
    }
    terminal_failure = _terminal_failure(result, exit_code=exit_code)
    if terminal_failure is not None:
        payload.update(terminal_failure)
    try:
        runs_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = runs_dir / DISCOVERY_REASONS_FILENAME
        temporary = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        file_descriptor = os.open(temporary, flags, 0o600)
        try:
            with os.fdopen(file_descriptor, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, target)
            target.chmod(0o600)
        finally:
            temporary.unlink(missing_ok=True)
    except OSError:
        # Diagnostics must never turn a survivable run into a failed one.
        pass


def _terminal_failure(
    result: dict[str, Any],
    *,
    exit_code: int,
) -> dict[str, str] | None:
    """Classify a failed child into operator-facing fields.

    The scheduler otherwise sees only exit 21, which collapses preflight,
    discovery, render validation, and watermark-removal failures into one alert.
    Values written here are bounded and sanitized because they cross the process
    boundary into Telegram and the operator diagnostic.
    """

    if exit_code not in {
        EXIT_PIPELINE_NO_SUITABLE_VIDEO,
        EXIT_PIPELINE_ERROR,
    }:
        return None

    render_output = result.get("render_output")
    if isinstance(render_output, dict) and render_output.get("error_message"):
        source_mark_unrepairable = bool(render_output.get("source_mark_unrepairable"))
        reason = str(render_output["error_message"])
        is_watermark_failure = source_mark_unrepairable or (
            "watermark" in reason.casefold()
            or "sourcemarkunrepairable" in reason.casefold()
        )
        category = "watermark_removal" if is_watermark_failure else "render"
    else:
        logs = [str(entry) for entry in (result.get("logs") or [])]
        reason = next(
            (
                entry
                for entry in reversed(logs)
                if entry.startswith(
                    (
                        "Preflight failed:",
                        "Scout discovery failed",
                        "Render failed",
                        SCOUT_NO_CANDIDATES_LOG,
                    )
                )
            ),
            logs[-1] if logs else "Pipeline failed without a recorded reason.",
        )
        if reason.startswith("Preflight failed:"):
            category = "preflight"
        elif reason.startswith("Scout discovery failed"):
            category = "discovery"
        elif reason.startswith("Render failed"):
            category = "render"
        elif exit_code == EXIT_PIPELINE_NO_SUITABLE_VIDEO:
            category = "no_candidate"
        else:
            category = "pipeline"

    return {
        "category": category,
        "summary": sanitize_feedback_text(reason, max_length=500),
    }


def _record_discovery_funnel(
    settings: Any,
    runs_dir: Path,
    route: str,
    exit_code: int,
    result: dict[str, Any],
) -> None:
    """Count this run against the reasons it stopped, so a day can be read.

    The sibling snapshot answers "why did this run find nothing" and is
    overwritten by the next cycle. At roughly a hundred cycles a day that
    cannot show which gate is rejecting everything, which is the question that
    matters when nothing has published for a week. Successful runs are recorded
    too: without that denominator a reason count says nothing about share.
    """

    try:
        found = exit_code != EXIT_PIPELINE_NO_SUITABLE_VIDEO
        DiscoveryFunnelLedger(settings, runs_dir=runs_dir).record(
            route=route,
            exit_code=exit_code,
            found_candidate=found,
            reason_codes=(
                ()
                if found
                else count_discovery_failure_reasons(result.get("logs") or [])
            ),
        )
    except Exception:  # noqa: BLE001 - diagnostics never fail a survivable run
        pass


def _terminal_exit_code(interrupted: bool, result: dict[str, Any]) -> int:
    """Classify the terminal graph outcome into a scheduler-visible exit code."""

    if interrupted:
        return 0
    if str(result.get("current_stage", "")) != PipelineStage.FAILED.value:
        return 0
    logs = result.get("logs") or []
    if any(SCOUT_NO_CANDIDATES_LOG in str(entry) for entry in logs):
        return EXIT_PIPELINE_NO_SUITABLE_VIDEO
    # The scout logs its exhaustion line only when discovery returned nothing at
    # all. Candidates that arrive and are then filtered by every gate are the
    # same outcome for the operator - nothing to review - but used to fall
    # through to EXIT_PIPELINE_ERROR and page as a failure. The brief is what
    # separates the two: without one, nothing was ever selected, so no later
    # stage can be the thing that broke.
    if result.get("active_brief") is None and count_discovery_failure_reasons(logs):
        return EXIT_PIPELINE_NO_SUITABLE_VIDEO
    return EXIT_PIPELINE_ERROR


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
