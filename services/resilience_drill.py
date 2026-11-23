"""Safe fault injection against disposable local state only."""

from __future__ import annotations

import json
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from backup_private_state import create_backup, initialize_key, verify_backup
from config import Settings
from models import Platform
from services.original_analysis import render_original_analysis
from services.original_analysis_workflow import (
    assemble_episode_manifest,
    initialize_episode_workspace,
)
from services.rights_ledger import RightsGrant
from services.telegram_review_registry import TelegramReviewRegistry
from services.uptime_heartbeat import SupervisorHeartbeat
from services.youtube_oauth_health import YouTubeOAuthHealthStore


def run_resilience_drill() -> dict[str, object]:
    """Run all scenarios without network calls, real renders, or live storage."""

    with tempfile.TemporaryDirectory(prefix="aap-resilience-") as temporary:
        root = Path(temporary).resolve()
        scenarios = {
            "expired_oauth": _expired_oauth(root),
            "telegram_outage": _telegram_outage(root),
            "full_disk": _full_disk(root),
            "killed_render": _killed_render(root),
            "corrupt_backup": _corrupt_backup(root),
            "stale_rights": _stale_rights(),
            "interrupted_sqlite": _interrupted_sqlite(root),
        }
    return {
        "passed": all(scenarios.values()),
        "storage": "isolated_temporary_directory_deleted",
        "external_side_effects": False,
        "scenarios": scenarios,
    }


def _expired_oauth(root: Path) -> bool:
    instant = datetime(2026, 9, 25, tzinfo=timezone.utc)
    (root / "oauth").mkdir()
    store = YouTubeOAuthHealthStore(
        Settings(_env_file=None), runs_dir=root / "oauth"
    )
    store.save(
        ready=True,
        reason_code="ready",
        expected_channel_id="channel",
        observed_channel_id="channel",
        token_revision="revision",
        now=instant,
        ttl_seconds=1,
    )
    return store.current(now=instant + timedelta(seconds=2)) is None


def _telegram_outage(root: Path) -> bool:
    registry = TelegramReviewRegistry(root / "telegram.sqlite")
    for minute in range(3):
        registry.record_transport_failure(
            "network_unavailable",
            now=datetime(2026, 9, 25, 12, minute, tzinfo=timezone.utc),
        )
    health = registry.transport_health()
    return health["consecutive_failures"] == 3 and health["reason_code"] == "network_unavailable"


def _full_disk(root: Path) -> bool:
    heartbeat = SupervisorHeartbeat(root / "heartbeat", interval_seconds=900)
    with patch.object(Path, "write_text", side_effect=OSError(28, "No space left")):
        outcome = heartbeat.observe_cycle(
            now=datetime(2026, 9, 25, tzinfo=timezone.utc)
        )
    return outcome.outage_gap is None


def _killed_render(root: Path) -> bool:
    workspace = Path(
        initialize_episode_workspace(root / "episodes", episode_id="killed-render")[
            "workspace"
        ]
    )
    brief_path = workspace / "episode-brief.json"
    brief = json.loads(brief_path.read_text(encoding="utf-8"))
    brief["fact_check_references"] = ["match report 2026-09-25"]
    brief_path.write_text(json.dumps(brief), encoding="utf-8")
    placeholder = workspace / "recordings" / "DROP-ONE-RECORDING-HERE.txt"
    placeholder.unlink()
    (workspace / "recordings" / "voice.wav").write_bytes(b"RIFFoperator-recorded")
    manifest = assemble_episode_manifest(workspace)

    class Killed:
        returncode = -9
        stdout = ""
        stderr = "killed"

    output = root / "killed.mp4"
    with patch("services.original_analysis.subprocess.run", return_value=Killed()):
        try:
            render_original_analysis(manifest, output, project_dir=root)
        except RuntimeError:
            return not output.exists() and not Path(f"{output}.provenance.json").exists()
    return False


def _corrupt_backup(root: Path) -> bool:
    project = root / "backup-project"
    project.mkdir()
    (project / ".env").write_text("MOCK_MODE=true\n", encoding="utf-8")
    key = root / "backup-key"
    initialize_key(key)
    archive, _ = create_backup(
        project_root=project,
        key_path=key,
        output_dir=root / "backups",
    )
    payload = bytearray(archive.read_bytes())
    payload[-1] ^= 1
    archive.write_bytes(payload)
    try:
        verify_backup(archive, key)
    except ValueError:
        return True
    return False


def _stale_rights() -> bool:
    instant = datetime(2026, 9, 25, tzinfo=timezone.utc)
    grant = RightsGrant(
        source_account="source",
        source_platform=Platform.TIKTOK,
        destination_platforms=frozenset({Platform.YOUTUBE_SHORTS}),
        licensor="Licensor",
        evidence_reference="contract:1",
        valid_from=instant - timedelta(days=30),
        valid_until=instant - timedelta(seconds=1),
        territories=frozenset({"worldwide"}),
        derivative_edits_allowed=True,
        commercial_use_allowed=True,
        audio_cleared=True,
        graphics_cleared=True,
    )
    return not grant.is_active_for(
        Platform.YOUTUBE_SHORTS,
        destination_territory="ca",
        at=instant,
    )


def _interrupted_sqlite(root: Path) -> bool:
    path = root / "interrupted.sqlite"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE events (value TEXT)")
    connection = sqlite3.connect(path)
    connection.execute("BEGIN IMMEDIATE")
    connection.execute("INSERT INTO events VALUES ('partial')")
    connection.close()  # Closing an uncommitted transaction simulates interruption.
    with sqlite3.connect(path) as check:
        return check.execute("SELECT COUNT(*) FROM events").fetchone() == (0,)


__all__ = ["run_resilience_drill"]
