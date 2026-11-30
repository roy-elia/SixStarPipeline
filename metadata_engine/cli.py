"""Command line: collect, discover, analyze, approve-playbook, write-metadata, report,
smoke-test, stats.

    .venv/bin/python -m metadata_engine <command> [--dry-run]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path

from metadata_engine import analyst, collector, discovery, report, uploads
from metadata_engine.claude import ClaudeCallFailed
from metadata_engine.secrets import YOUTUBE_KEY_NAME, MissingSecretError, require_secret
from metadata_engine.settings import DEFAULT_CONFIG_PATH, ConfigError, EngineConfig, load_config
from metadata_engine.store import Store, quota_day, utc_now
from metadata_engine.writer import (
    MetadataWriter,
    VideoContext,
    validate,
    write_with_fallback,
)
from metadata_engine.youtube_api import QuotaMeter, YouTubeClient
from services.youtube_metadata_rules import YouTubeRuleSet, youtube_rules

log = logging.getLogger("metadata_engine")

SAMPLE_PLAYBOOK_PATH = Path(__file__).with_name("sample_playbook.md")
# Fixed so that consecutive smoke tests send byte-identical requests.
SMOKE_CONTEXT = VideoContext(
    players=["jason"],
    event=None,
    date=None,
    moment="police chase ending in a helicopter crash",
    notes="Fixed sample context for the smoke test. Not a real upload.",
)
# Default prompt-cache lifetime; a run after this cannot expect a hit.
CACHE_TTL_SECONDS = 300


def _pipeline_settings():
    """The pipeline's Settings (reads .env from the working directory)."""

    from config import get_settings

    return get_settings()


def _derived_metrics_allowed() -> bool:
    """Google's derived-metrics amendment, as the operator attested it."""

    return bool(_pipeline_settings().youtube_derived_metrics_compliance_accepted)


def _rules() -> YouTubeRuleSet:
    return youtube_rules(_pipeline_settings())


def _link_uploads(store: Store) -> int | None:
    """Copy YouTube video ids from the publish ledger. None when unreadable."""

    try:
        published = uploads.published_youtube_videos(_pipeline_settings())
    except Exception as exc:  # noqa: BLE001 - linking is best effort
        log.warning("could not read the publish ledger: %s", type(exc).__name__)
        return None
    return uploads.link_uploads(store, published)


def _print(data: object) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False, default=str))


def _youtube(config: EngineConfig, store: Store, command: str) -> YouTubeClient:
    meter = QuotaMeter(store=store, budget=config.collector.daily_quota_budget, command=command)
    return YouTubeClient(require_secret(YOUTUBE_KEY_NAME), meter)


def _run_quota_command(config: EngineConfig, store: Store, command: str, work) -> int:
    client = _youtube(config, store, command)
    meter = client.meter
    store.start_run(run_id=meter.run_id, command=command, now=utc_now())
    try:
        summary = work(client)
    finally:
        client.close()
    store.finish_run(
        run_id=meter.run_id,
        units_used=meter.used_this_run,
        stopped_reason=summary.stopped_reason,
        summary=summary.as_dict(),
        now=utc_now(),
    )
    log.info(
        "%s used %d quota units (%d used today of %d budget)",
        command,
        meter.used_this_run,
        meter.used_today(),
        config.collector.daily_quota_budget,
    )
    _print({"units_used": meter.used_this_run, **summary.as_dict()})
    return 0


def cmd_collect(config: EngineConfig, store: Store, args: argparse.Namespace) -> int:
    if args.dry_run:
        plan = collector.plan(config, store)
        plan["quota_used_today"] = store.quota_used_on(quota_day(utc_now()))
        _print({"dry_run": True, "would": "collect", **plan})
        return 0
    if not config.channels and not config.own_channel:
        log.error("no seed channels in the config; add them under 'channels:'")
        return 1
    code = _run_quota_command(
        config, store, "collect", lambda client: collector.collect(config, store, client)
    )
    linked = _link_uploads(store)
    if linked is not None:
        log.info("linked %d uploaded Shorts to their YouTube video ids", linked)
    return code


def cmd_discover(config: EngineConfig, store: Store, args: argparse.Namespace) -> int:
    allowed = discovery.queries_allowed(config, store, utc_now())
    if args.dry_run:
        _print(
            {
                "dry_run": True,
                "would": "discover",
                "enabled": config.discovery.enabled,
                "queries_this_run": allowed,
                "weekly_query_cap": config.discovery.max_queries_per_week,
                "estimated_units": len(allowed),
                "pending_candidates": len(store.candidates()),
            }
        )
        return 0
    if not config.discovery.enabled:
        log.error("discovery is off; set discovery.enabled: true in the config to run it")
        return 1
    code = _run_quota_command(
        config, store, "discover", lambda client: discovery.discover(config, store, client)
    )
    pending = [dict(row) for row in store.candidates()]
    _print({"pending_candidates": pending, "note": "approve by adding ids to channels: by hand"})
    return code


def cmd_analyze(config: EngineConfig, store: Store, args: argparse.Namespace) -> int:
    summary, examples, scored = analyst.build_inputs(config, store)
    rules = _rules()
    if args.dry_run:
        message = analyst.user_message(summary, examples, rules.as_data())
        _print(
            {
                "dry_run": True,
                "would": "analyze",
                "model": config.analyst.model,
                "effort": config.analyst.effort,
                "eligible_videos": len(scored),
                "approx_input_tokens": (len(analyst.SYSTEM_PROMPT) + len(message)) // 4,
                "max_tokens": config.analyst.max_tokens,
                "staged_playbook_path": str(config.staged_playbook_path),
                "derived_metrics_accepted": _derived_metrics_allowed(),
                "rules": {rule.key: rule.enabled for rule in rules.rules},
            }
        )
        return 0
    result = asyncio.run(analyst.analyze(config, store, _pipeline_settings(), rules=rules))
    _print(
        {
            **asdict(result),
            "next": (
                f"read {result.staged_path}, then make it live with: "
                f"approve-playbook --sha256 {result.staged_sha256}"
            ),
        }
    )
    return 0


def cmd_approve_playbook(config: EngineConfig, store: Store, args: argparse.Namespace) -> int:
    try:
        live = analyst.approve_playbook(config, _pipeline_settings(), sha256=args.sha256)
    except analyst.PlaybookApprovalError as exc:
        log.error("playbook not approved: %s", exc)
        return 1
    _print({"approved": True, "playbook_path": str(live)})
    return 0


def cmd_write(config: EngineConfig, store: Store, args: argparse.Namespace) -> int:
    context = VideoContext(
        players=[p.strip() for p in (args.players or "").split(",") if p.strip()],
        event=args.event,
        date=args.date,
        moment=args.moment or "",
        notes=args.notes,
    )
    if args.dry_run:
        playbook = (
            config.playbook_path.read_text(encoding="utf-8")
            if config.playbook_path.is_file()
            else None
        )
        _print(
            {
                "dry_run": True,
                "would": "write-metadata",
                "model": config.writer.model,
                "effort": config.writer.effort,
                "playbook_found": playbook is not None,
                "playbook_chars": len(playbook or ""),
                "user_message": context.as_prompt(),
            }
        )
        return 0
    outcome = asyncio.run(
        write_with_fallback(
            config, context, settings=_pipeline_settings(), house_rules=_rules().writer_text()
        )
    )
    _print(
        {
            "metadata": asdict(outcome.metadata) if outcome.metadata else None,
            "fallback_reason": outcome.fallback_reason,
            "attempts": outcome.attempts,
            "errors": outcome.errors,
            "note": None
            if outcome.metadata
            else "the pipeline would use its local-model path for this video",
        }
    )
    return 0 if outcome.metadata else 1


def cmd_report(config: EngineConfig, store: Store, args: argparse.Namespace) -> int:
    if not args.no_link:
        _link_uploads(store)
    if args.check_links:
        links = report.check_links(store)
        if args.json:
            _print(links)
        else:
            print(report.format_check_links(links))
        return 0
    result = report.build_report(store, derived_allowed=_derived_metrics_allowed())
    if args.json:
        _print(result)
    else:
        print(report.format_report(result))
    return 0


def cmd_smoke(config: EngineConfig, store: Store, args: argparse.Namespace) -> int:
    real = config.playbook_path.is_file()
    playbook_path = config.playbook_path if real else SAMPLE_PLAYBOOK_PATH
    rules = _rules()
    if not args.live:
        if args.dry_run:
            _print(
                {
                    "dry_run": True,
                    "would": "smoke-test --live: one billed writer call",
                    "model": config.writer.model,
                    "effort": config.writer.effort,
                    "playbook": str(playbook_path),
                    "user_message": SMOKE_CONTEXT.as_prompt(),
                }
            )
            return 0
        log.error(
            "smoke-test makes a real, billed Claude call with a fixed sample video. "
            "Re-run with --live to allow it, or --dry-run to see what it would send."
        )
        return 2
    previous = store.last_smoke_test_at()
    writer = MetadataWriter(
        config,
        _pipeline_settings(),
        playbook_path.read_text(encoding="utf-8"),
        house_rules=rules.writer_text(),
        purpose="metadata_smoke_test",
    )
    outcome = asyncio.run(writer.write(SMOKE_CONTEXT))
    if outcome.metadata is not None:
        errors = validate(
            outcome.metadata,
            SMOKE_CONTEXT,
            roster=config.players,
            max_hashtags=config.writer.max_hashtags,
        )
    else:
        errors = outcome.errors
    cached = sum(call["cache_read_input_tokens"] for call in outcome.calls)
    written = sum(call["cache_creation_input_tokens"] for call in outcome.calls)
    if outcome.calls:
        try:
            store.record_smoke_test(cache_read_tokens=cached, now=utc_now())
        except Exception as exc:  # noqa: BLE001 - only the cache verdict uses it
            log.warning("could not note this smoke test: %s", type(exc).__name__)
    if cached > 0:
        cache_verdict = f"Prompt cache hit: {cached} input tokens were read from the cache."
    elif previous is not None and (utc_now() - previous).total_seconds() < CACHE_TTL_SECONDS:
        cache_verdict = (
            "No cache hit, although the previous smoke test ran "
            f"{int((utc_now() - previous).total_seconds())} s ago. Prompt caching is "
            "not working for this prompt."
        )
    else:
        cache_verdict = (
            f"No cache hit. Expected on a first run: this call wrote {written} tokens "
            f"to the cache. Run again within {CACHE_TTL_SECONDS // 60} minutes; the "
            "second run should show cached input tokens above zero."
        )
    _print(
        {
            "playbook": str(playbook_path),
            "playbook_is_sample": not real,
            "returned_json": outcome.responses,
            "validation": {"passed": outcome.metadata is not None and not errors, "errors": errors},
            "fallback_reason": outcome.fallback_reason,
            "usage_per_call": outcome.calls,
            "cost_usd_from_spend_ledger": round(sum(c["cost_usd"] for c in outcome.calls), 6),
            "cached_input_tokens": cached,
            "cache": cache_verdict,
        }
    )
    return 0 if outcome.metadata is not None else 1


def cmd_stats(config: EngineConfig, store: Store, args: argparse.Namespace) -> int:
    now = utc_now()
    total, shorts = store.video_count()
    playbook = config.playbook_path
    try:
        from services.api_spend import read_status

        status = read_status(_pipeline_settings())
        claude_spend: object = status.as_dict() if status is not None else "no spend ledger yet"
    except Exception as exc:  # noqa: BLE001 - stats should print the rest anyway
        claude_spend = f"unavailable: {type(exc).__name__}"
    _print(
        {
            "quota_day_pacific": quota_day(now),
            "quota_used_today": store.quota_used_on(quota_day(now)),
            "quota_daily_budget": config.collector.daily_quota_budget,
            "recent_runs": [
                {k: row[k] for k in ("command", "started_at", "units_used", "stopped_reason")}
                for row in store.recent_runs(5)
            ],
            "videos": total,
            "likely_shorts": shorts,
            "pending_candidates": len(store.candidates()),
            "own_uploads_recorded": len(store.uploads()),
            # The pipeline's shared ledger: engine calls are labelled metadata_*.
            "claude_spend": claude_spend,
            "playbook": str(playbook) if playbook.is_file() else None,
        }
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="metadata_engine", description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, helptext in (
        ("collect", "fetch recent uploads and stats for seed channels"),
        ("discover", "propose new channels with search.list (off by default)"),
        ("analyze", "compute stats and stage a new playbook with Claude for approval"),
        ("write-metadata", "draft metadata for one video (testing)"),
        ("smoke-test", "one real, billed writer call with a fixed sample (needs --live)"),
    ):
        command = sub.add_parser(name, help=helptext)
        command.add_argument("--dry-run", action="store_true", help="print the plan; spend nothing")
        if name == "write-metadata":
            command.add_argument("--players", help="comma-separated player names")
            command.add_argument("--event")
            command.add_argument("--date")
            command.add_argument("--moment", help="type of moment, e.g. 'tweener winner'")
            command.add_argument("--notes")
        if name == "smoke-test":
            command.add_argument(
                "--live", action="store_true", help="allow the real, billed API call"
            )
    report_parser = sub.add_parser("report", help="compare your own Shorts by backend")
    report_parser.add_argument("--json", action="store_true", help="print JSON")
    report_parser.add_argument(
        "--check-links",
        action="store_true",
        help="list uploads and whether each is linked to a YouTube video id",
    )
    report_parser.add_argument(
        "--no-link", action="store_true", help="skip reading the publish ledger"
    )
    approve_parser = sub.add_parser(
        "approve-playbook", help="make the staged playbook the one the writer uses"
    )
    approve_parser.add_argument(
        "--sha256", required=True, help="the staged playbook's digest, as analyze printed it"
    )
    sub.add_parser("stats", help="quota and Claude spend")
    return parser


COMMANDS = {
    "collect": cmd_collect,
    "discover": cmd_discover,
    "analyze": cmd_analyze,
    "approve-playbook": cmd_approve_playbook,
    "write-metadata": cmd_write,
    "report": cmd_report,
    "smoke-test": cmd_smoke,
    "stats": cmd_stats,
}


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    # httpx logs full request lines at INFO; keep it quiet regardless.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        log.error("config error: %s", exc)
        return 2
    store = Store(config.storage.database)
    try:
        return COMMANDS[args.command](config, store, args)
    except MissingSecretError as exc:
        log.error("%s", exc)
        return 2
    except ClaudeCallFailed as exc:
        log.error("Claude call failed: %s", exc)
        return 1
    finally:
        store.close()
