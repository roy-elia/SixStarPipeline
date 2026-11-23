"""Collect every check needed to explain a failing scheduled run, in one pass.

A failed cycle alerts with an exit code, and exit 21 covers preflight and
discovery alike, so the same alert can mean expired source rights, a stale
extractor, an unresolvable node binary or a refused connection. Answering
"which one is it today" has meant running half a dozen commands by hand. This
runs all of them read-only and prints one report.

Nothing here mutates state, and no secret is printed: only whether a value is
set, never the value itself.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
SECTION = "=" * 72


def _print_section(title: str) -> None:
    print(f"\n{SECTION}\n{title}\n{SECTION}")


def _load_settings():
    try:
        from config import get_settings

        return get_settings()
    except Exception as exc:  # noqa: BLE001 - a broken .env must still report
        print(f"  settings failed to load: {exc.__class__.__name__}: {exc}")
        return None


def _candidate_paths(requested: Path) -> list[tuple[str, Path]]:
    """The configured path plus the private location the app really uses.

    A ledger is not stored where its setting points: rights_ledger.py resolves
    through dedicated_storage_path(), which relocates the file into a private
    "<parent>/.alcaraz-attack-pipeline-<category>/" leaf. Checking only the
    configured path reports a perfectly healthy ledger as missing, so both are
    probed and whichever exists is the one that gets read.
    """

    candidates: list[tuple[str, Path]] = [("configured", requested)]
    try:
        from services.checkpoint_security import dedicated_storage_path
    except Exception:  # noqa: BLE001 - a diagnostic must not depend on imports
        return candidates
    for category in ("ledgers", "budget", "state"):
        try:
            resolved = dedicated_storage_path(requested, category)
        except Exception:  # noqa: BLE001
            continue
        if resolved != requested and all(resolved != p for _, p in candidates):
            candidates.append((f"private/{category}", resolved))
    return candidates


def _report_rights(settings) -> None:
    """Compare the CLI's ledger with the one scheduled runs actually read.

    manage_rights.py resolves rights_ledger_path from .env, while run_pipeline
    and scheduler override RIGHTS_LEDGER_PATH to <runs-dir>/rights_ledger.sqlite
    at startup. When those disagree the CLI can show a healthy grant that the
    scheduled run never sees, so both are resolved and compared here.
    """

    _print_section("RIGHTS GRANTS")
    configured = Path(getattr(settings, "rights_ledger_path", "runs/rights_ledger.sqlite"))
    configured = configured if configured.is_absolute() else PROJECT_DIR / configured
    runtime = PROJECT_DIR / "runs" / "rights_ledger.sqlite"

    print(f"  configured (.env / manage_rights.py): {configured}")
    print(f"  runtime (scheduled runs):             {runtime}")
    if configured.resolve() != runtime.resolve():
        print("  *** MISMATCH: the CLI and the scheduled pipeline read different files.")
        print("      A grant visible to manage_rights.py may be invisible to the run.")

    found = False
    for base_label, base in (("configured", configured), ("runtime", runtime)):
        for suffix, path in _candidate_paths(base):
            if not path.exists():
                continue
            found = True
            print(f"  [{base_label}] reading {path}")
            _print_grants(f"{base_label}:{suffix}", path)
        if configured.resolve() == runtime.resolve():
            break
    if not found:
        print("  NO LEDGER FOUND at the configured path or its private location")
        print("  -> named-profile preflight cannot pass. Confirm with:")
        print("     .venv/bin/python run_pipeline.py --preflight-only "
              "--route youtube_to_tiktok --accounts example_creator_b example_creator_d")


def _print_grants(label: str, path: Path) -> None:
    now = datetime.now(timezone.utc)
    try:
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as connection:
            rows = connection.execute(
                "SELECT source_account, source_platform, valid_from, valid_until,"
                " revoked_at FROM rights_grants ORDER BY valid_until DESC"
            ).fetchall()
    except sqlite3.Error as exc:
        print(f"  [{label}] unreadable: {exc}")
        return
    if not rows:
        print(f"  [{label}] EMPTY: no grants at all -> preflight fails every run")
        return
    for account, platform, valid_from, valid_until, revoked_at in rows:
        try:
            expires = datetime.fromisoformat(valid_until)
        except ValueError:
            status = "UNPARSEABLE valid_until"
        else:
            if revoked_at:
                status = f"REVOKED at {revoked_at}"
            elif expires <= now:
                status = f"EXPIRED {(now - expires).days}d ago"
            else:
                status = f"active, {(expires - now).days}d left"
        print(f"  [{label}] {account} ({platform}): {valid_from} -> {valid_until}  [{status}]")


def _report_extractor(settings) -> None:
    _print_section("EXTRACTOR AND EXECUTABLES")
    if importlib.util.find_spec("yt_dlp") is None:
        print("  yt-dlp: NOT INSTALLED -> preflight fails")
    else:
        for label, args in (("version", ["--version"]), ("help", ["--help"])):
            try:
                done = subprocess.run(
                    [sys.executable, "-m", "yt_dlp", *args],
                    capture_output=True, text=True, timeout=60, check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                print(f"  yt-dlp {label}: failed ({exc.__class__.__name__})")
                continue
            if label == "version":
                print(f"  yt-dlp version: {done.stdout.strip()}")
            else:
                has_flag = "--no-js-runtimes" in done.stdout
                print(f"  yt-dlp supports --no-js-runtimes: {has_flag}")
                if not has_flag:
                    print("  *** discovery passes that flag; without it yt-dlp exits 2 every run")

    node_bin = getattr(settings, "remotion_node_bin", "node") if settings else "node"
    ffmpeg_bin = getattr(settings, "ffmpeg_bin", "ffmpeg") if settings else "ffmpeg"
    for name, configured in (("node", node_bin), ("ffmpeg", ffmpeg_bin)):
        located = configured if Path(configured).is_absolute() else shutil.which(configured)
        print(f"  {name} ({configured}): {located or 'NOT FOUND ON PATH -> preflight fails'}")


def _report_budget(settings) -> None:
    _print_section("RENDER BUDGET (today, UTC)")
    requested = getattr(settings, "run_budget_path", None) if settings else None
    requested = Path(requested) if requested else PROJECT_DIR / "runs" / "run_budget.sqlite"
    requested = requested if requested.is_absolute() else PROJECT_DIR / requested
    ceiling = getattr(settings, "run_budget_max_daily_renders", None) if settings else None
    print(f"  ceiling (RUN_BUDGET_MAX_DAILY_RENDERS): {ceiling}")
    path = next(
        (candidate for _, candidate in _candidate_paths(requested) if candidate.exists()),
        None,
    )
    if path is None:
        print(f"  no budget ledger at {requested} or its private location")
        return
    print(f"  reading {path}")
    today = datetime.now(timezone.utc).date().isoformat()
    try:
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as connection:
            rows = connection.execute(
                "SELECT state, COUNT(*), COALESCE(SUM(renders), 0) FROM reservations"
                " WHERE utc_day = ? GROUP BY state",
                (today,),
            ).fetchall()
    except sqlite3.Error as exc:
        print(f"  unreadable: {exc}")
        return
    allocated = 0
    for state, count, renders in rows:
        print(f"  {state}: {count} reservation(s), {renders} render(s)")
        if state in {"reserved", "committed"}:
            allocated += renders
    if isinstance(ceiling, int):
        print(f"  remaining today: {max(0, ceiling - allocated)}")
    print("  note: renders stuck in 'reserved' are orphans from killed runs")


def _report_flags(settings) -> None:
    _print_section("SCHEDULING FLAGS")
    if settings is None:
        return
    for name in (
        "scheduler_youtube_daily_post_goal_enabled",
        "scheduler_runs_per_day",
        "scheduler_posting_window_enabled",
        "max_daily_posts_per_destination",
        "youtube_discovery_provider",
        "use_mock_renderer",
        "use_mock_scraper",
    ):
        print(f"  {name.upper()}: {getattr(settings, name, '<unset>')}")


def _report_operator_blockers(settings) -> None:
    _print_section("OPERATOR BLOCKERS")
    if settings is None:
        print("  unavailable because settings did not load")
        return
    from services.operations_status import operator_blockers

    blockers = operator_blockers(settings)
    if not blockers:
        print("  none")
        return
    for blocker in blockers:
        print(f"  [{blocker['code']}] {blocker['summary']}")
        print(f"  -> {blocker['action']}")


def _report_last_failure() -> None:
    _print_section("LAST RECORDED FAILURE")
    path = PROJECT_DIR / "runs" / "last_discovery_reasons.json"
    if not path.exists():
        print("  none recorded")
        return
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"  unreadable: {exc}")
        return
    if not isinstance(payload, dict):
        print("  unreadable: expected a JSON object")
        return
    for name in ("route", "stage", "category", "summary", "exit_code"):
        value = payload.get(name)
        if value not in (None, ""):
            print(f"  {name}: {value}")
    if payload.get("summary"):
        return
    reasons = payload.get("reasons")
    if isinstance(reasons, list) and reasons:
        print("  detail:")
        for reason in reasons[-3:]:
            print(f"    - {str(reason)[:300]}")


def main() -> int:
    print(f"Alcaraz Attack Pipeline diagnostic — {datetime.now(timezone.utc).isoformat()}")
    print(f"project: {PROJECT_DIR}")
    settings = _load_settings()
    _report_rights(settings)
    _report_extractor(settings)
    _report_budget(settings)
    _report_flags(settings)
    _report_operator_blockers(settings)
    _report_last_failure()
    print(f"\n{SECTION}\nDone. No state was modified.\n{SECTION}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
