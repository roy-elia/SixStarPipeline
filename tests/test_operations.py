"""Tests for the isolated queue canary and loopback operations surface."""

from __future__ import annotations

import json
import sqlite3
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

import operations
import services.candidate_queue as candidate_queue
import services.operations_status as operations_status
from config import Settings
from models import PipelineStage, Platform
from services.audit import AuditService
from services.operations_status import OperationsStatusService
from services.source_registry import SourceRegistry
from services.telegram_review_registry import TelegramReviewRegistry
from services.uptime_heartbeat import SupervisorHeartbeat
from services.youtube_oauth_health import YouTubeOAuthHealthStore
from services.watermark_quarantine import WatermarkQuarantineStore


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        mock_mode=True,
        audit_runs_dir=tmp_path / "runs",
        candidate_queue_path=tmp_path / "runs" / "candidate_queue.sqlite",
        source_registry_path=tmp_path / "runs" / "source_registry.sqlite",
        youtube_oauth_health_path=tmp_path / "runs" / "oauth_health.sqlite",
        oauth_token_store_path=tmp_path / "runs" / ".secrets" / "tokens.json",
        anthropic_spend_ledger_path=tmp_path / "runs" / "api_spend.sqlite",
        _env_file=None,
    )


def test_queue_canary_is_isolated_from_configured_production_path(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    result = operations.run_queue_canary(settings)

    assert result["passed"] is True
    assert result["checks"] == [
        "depth",
        "fifo",
        "terminal_states",
        "production_isolation",
    ]
    assert not settings.candidate_queue_path.exists()


def test_status_projection_excludes_private_identifiers(
    tmp_path: Path,
    monkeypatch,
) -> None:
    settings = _settings(tmp_path)
    (tmp_path / "runs").mkdir()
    monkeypatch.setattr(
        operations_status,
        "inspect_status",
        lambda label: {
            "installed": True,
            "loaded": True,
            "healthy": True,
            "state": "running",
            "pid": 123,
            "plist": "/private/secret/path",
        },
    )

    snapshot = OperationsStatusService(
        settings,
        runs_dir=tmp_path / "runs",
    ).snapshot()
    serialized = json.dumps(snapshot)

    assert snapshot["agent"]["installed"] is True
    assert snapshot["agent"]["loaded"] is True
    assert snapshot["agent"]["process_running"] is True
    assert snapshot["agent"]["state"] == "running"
    assert "pid" not in serialized
    assert "/private/secret/path" not in serialized
    assert "source_key" not in serialized
    assert "content_sha256" not in serialized


def test_queue_status_names_the_discovery_blocker_when_oauth_is_ready(
    tmp_path: Path,
    monkeypatch,
) -> None:
    settings = _settings(tmp_path)
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    oauth_store = YouTubeOAuthHealthStore(settings, runs_dir=runs_dir)
    now = datetime.now(timezone.utc)
    oauth_store.save(
        ready=True,
        reason_code="ready",
        expected_channel_id="channel",
        observed_channel_id="channel",
        token_revision=oauth_store.token_revision(settings),
        now=now,
        ttl_seconds=7200,
    )
    monkeypatch.setattr(
        OperationsStatusService,
        "_latest_discovery_failure_reasons",
        lambda self: ["already_used", "previously_rejected"],
    )
    monkeypatch.setattr(
        operations_status,
        "inspect_status",
        lambda _label: {"healthy": True, "state": "running"},
    )

    snapshot = OperationsStatusService(settings, runs_dir=runs_dir).snapshot(now=now)

    assert snapshot["queue"]["blocked_by"] == "discovery_already_used"


def test_status_warns_before_telegram_update_retention_horizon(
    tmp_path: Path,
    monkeypatch,
) -> None:
    settings = _settings(tmp_path)
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    registry = TelegramReviewRegistry(
        runs_dir / settings.telegram_review_registry_path.name
    )
    observed = datetime(2026, 9, 10, tzinfo=timezone.utc)
    registry.record_transport_success(now=observed)
    monkeypatch.setattr(
        operations_status,
        "inspect_status",
        lambda _label: {"healthy": False, "state": "offline"},
    )

    warning = OperationsStatusService(settings, runs_dir=runs_dir).snapshot(
        now=observed + timedelta(hours=12)
    )
    critical = OperationsStatusService(settings, runs_dir=runs_dir).snapshot(
        now=observed + timedelta(hours=20)
    )

    assert warning["telegram_transport"]["retention_horizon_state"] == "warning"
    assert "telegram_poll_retention_warning" in warning["alerts"]
    assert critical["telegram_transport"]["retention_horizon_state"] == "critical"
    assert "telegram_poll_retention_critical" in critical["alerts"]


def test_status_does_not_call_a_live_pid_route_ready_after_repeated_failures(
    tmp_path: Path,
    monkeypatch,
) -> None:
    settings = _settings(tmp_path)
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    heartbeat = SupervisorHeartbeat(runs_dir, interval_seconds=900)
    heartbeat.record_cycle_outcome(21, now=datetime(2026, 9, 10, tzinfo=timezone.utc))
    heartbeat.record_cycle_outcome(
        21,
        now=datetime(2026, 9, 10, 0, 15, tzinfo=timezone.utc),
    )
    monkeypatch.setattr(
        operations_status,
        "inspect_status",
        lambda _label: {
            "installed": True,
            "loaded": True,
            "healthy": True,
            "state": "running",
        },
    )

    snapshot = OperationsStatusService(settings, runs_dir=runs_dir).snapshot(
        now=datetime(2026, 9, 10, 0, 16, tzinfo=timezone.utc)
    )

    assert snapshot["agent"]["process_running"] is True
    assert snapshot["agent"]["route_ready"] is False
    assert snapshot["agent"]["consecutive_route_failures"] == 2
    assert "route_repeatedly_failing" in snapshot["alerts"]


def test_status_marks_route_unready_after_first_failed_cycle(
    tmp_path: Path,
    monkeypatch,
) -> None:
    settings = _settings(tmp_path)
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    heartbeat = SupervisorHeartbeat(runs_dir, interval_seconds=900)
    heartbeat.observe_cycle(now=datetime(2026, 9, 10, tzinfo=timezone.utc))
    heartbeat.record_cycle_outcome(21, now=datetime(2026, 9, 10, tzinfo=timezone.utc))
    monkeypatch.setattr(
        operations_status,
        "inspect_status",
        lambda _label: {
            "installed": True,
            "loaded": True,
            "healthy": True,
            "state": "running",
        },
    )

    snapshot = OperationsStatusService(settings, runs_dir=runs_dir).snapshot(
        now=datetime(2026, 9, 10, 0, 1, tzinfo=timezone.utc)
    )

    assert snapshot["agent"]["route_ready"] is False


def test_status_requires_a_recent_cycle_for_route_readiness(
    tmp_path: Path,
    monkeypatch,
) -> None:
    settings = _settings(tmp_path)
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    heartbeat = SupervisorHeartbeat(runs_dir, interval_seconds=900)
    heartbeat.observe_cycle(now=datetime(2026, 9, 10, tzinfo=timezone.utc))
    heartbeat.record_cycle_outcome(20, now=datetime(2026, 9, 10, tzinfo=timezone.utc))
    oauth_store = YouTubeOAuthHealthStore(settings, runs_dir=runs_dir)
    oauth_store.save(
        ready=True,
        reason_code="ready",
        expected_channel_id="channel",
        observed_channel_id="channel",
        token_revision=oauth_store.token_revision(settings),
        now=datetime(2026, 9, 10, tzinfo=timezone.utc),
        ttl_seconds=7200,
    )
    monkeypatch.setattr(
        operations_status,
        "inspect_status",
        lambda _label: {
            "installed": True,
            "loaded": True,
            "healthy": True,
            "state": "running",
        },
    )
    service = OperationsStatusService(settings, runs_dir=runs_dir)

    recent = service.snapshot(
        now=datetime(2026, 9, 10, 0, 1, tzinfo=timezone.utc)
    )
    stale = service.snapshot(now=datetime(2026, 9, 10, 1, 0, tzinfo=timezone.utc))

    assert recent["agent"]["route_ready"] is True
    assert stale["agent"]["route_ready"] is False
    assert "route_cycle_stale" in stale["alerts"]


def test_route_cycle_stale_measures_lateness_past_the_scheduled_cycle(
    tmp_path: Path,
    monkeypatch,
) -> None:
    settings = _settings(tmp_path)
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    start = datetime(2026, 9, 10, tzinfo=timezone.utc)
    heartbeat = SupervisorHeartbeat(runs_dir, interval_seconds=900)
    heartbeat.observe_cycle(now=start)
    heartbeat.record_cycle_outcome(20, now=start + timedelta(minutes=30))
    # A no-candidate backoff: the next cycle is not due for two hours.
    heartbeat.expect_next_cycle(7200, now=start + timedelta(minutes=30))
    monkeypatch.setattr(
        operations_status,
        "inspect_status",
        lambda _label: {
            "installed": True,
            "loaded": True,
            "healthy": True,
            "state": "running",
        },
    )
    service = OperationsStatusService(settings, runs_dir=runs_dir)

    # Two hours after the last start, but still before the next one was due.
    waiting = service.snapshot(now=start + timedelta(hours=2))
    # An hour past the due time.
    late = service.snapshot(now=start + timedelta(hours=3, minutes=30))

    assert "route_cycle_stale" not in waiting["alerts"]
    assert "route_cycle_stale" in late["alerts"]


def test_status_reports_backup_freshness_and_key_colocation(
    tmp_path: Path,
    monkeypatch,
) -> None:
    settings = _settings(tmp_path)
    runs_dir = tmp_path / "runs"
    backup_dir = runs_dir / "backups"
    key_dir = runs_dir / ".secrets"
    backup_dir.mkdir(parents=True)
    key_dir.mkdir()
    key_dir.chmod(0o700)
    archive = backup_dir / "state.aapbackup"
    archive.write_bytes(b"encrypted")
    (key_dir / "private-backup.key").write_bytes(b"key")
    monkeypatch.setattr(
        operations_status,
        "inspect_status",
        lambda _label: {"healthy": False, "state": "offline"},
    )
    observed = datetime.fromtimestamp(archive.stat().st_mtime, timezone.utc)

    snapshot = OperationsStatusService(settings, runs_dir=runs_dir).snapshot(
        now=observed + timedelta(days=8)
    )

    assert snapshot["private_backup"]["archives"] == 1
    assert snapshot["private_backup"]["stale"] is True
    assert snapshot["private_backup"]["verification_current"] is False
    assert snapshot["private_backup"]["key_colocated"] is True
    assert "private_backup_stale" in snapshot["alerts"]
    assert "private_backup_key_colocated" in snapshot["alerts"]


def test_status_accepts_only_a_receipt_for_the_newest_backup(
    tmp_path: Path,
    monkeypatch,
) -> None:
    settings = _settings(tmp_path)
    runs_dir = tmp_path / "runs"
    backup_dir = runs_dir / "backups"
    backup_dir.mkdir(parents=True)
    archive = backup_dir / "state.aapbackup"
    archive.write_bytes(b"encrypted")
    observed = datetime.fromtimestamp(archive.stat().st_mtime, timezone.utc)
    (backup_dir / ".last_verified.json").write_text(
        json.dumps(
            {
                "verified_at": (observed + timedelta(seconds=1)).isoformat(),
                "archive_name": archive.name,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        operations_status,
        "inspect_status",
        lambda _label: {"healthy": False, "state": "offline"},
    )

    current = OperationsStatusService(settings, runs_dir=runs_dir).snapshot(
        now=observed + timedelta(days=1)
    )
    assert current["private_backup"]["verification_current"] is True
    assert current["private_backup"]["stale"] is False

    (backup_dir / "newer.aapbackup").write_bytes(b"encrypted-again")
    mismatched = OperationsStatusService(settings, runs_dir=runs_dir).snapshot(
        now=datetime.now(timezone.utc)
    )
    assert mismatched["private_backup"]["verification_current"] is False
    assert mismatched["private_backup"]["stale"] is True


def test_status_projects_allowlisted_latest_discovery_failure_codes(
    tmp_path: Path,
    monkeypatch,
) -> None:
    settings = _settings(tmp_path)
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    AuditService(settings, runs_dir=runs_dir).record_event(
        "private-thread",
        "pipeline_completed",
        stage=PipelineStage.FAILED.value,
        state={
            "current_stage": PipelineStage.FAILED.value,
            "logs": [
                "Filtered 3 candidates below 50,000 views.",
                "Rejected source secret-source-id: local vision did not confirm "
                "one coherent moment in the high-edit source.",
            ],
        },
    )
    monkeypatch.setattr(
        operations_status,
        "inspect_status",
        lambda label: {
            "installed": True,
            "loaded": True,
            "healthy": True,
            "state": "running",
        },
    )

    snapshot = OperationsStatusService(
        settings,
        runs_dir=runs_dir,
    ).snapshot()
    serialized = json.dumps(snapshot)

    assert snapshot["discovery"]["latest_failure_reason_codes"] == [
        "view_floor",
        "high_edit_incoherent",
    ]
    assert "discovery_view_floor" in snapshot["alerts"]
    assert "secret-source-id" not in serialized


def test_status_excludes_disabled_sources_from_active_health_counts(
    tmp_path: Path,
    monkeypatch,
) -> None:
    settings = _settings(tmp_path)
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    registry = SourceRegistry(settings, runs_dir=runs_dir)
    registry.register_many(
        ["healthy", "retired"],
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
    )
    registry.record_success(
        "healthy",
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        candidate_count=3,
        tennis_candidate_count=2,
        max_view_count=100_000,
    )
    registry.record_failure(
        "retired",
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        error_type="profile_empty",
    )
    registry.set_enabled(
        "retired",
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        enabled=False,
    )
    monkeypatch.setattr(
        operations_status,
        "inspect_status",
        lambda label: {
            "installed": True,
            "loaded": True,
            "healthy": True,
            "state": "running",
        },
    )

    source_health = OperationsStatusService(
        settings,
        runs_dir=runs_dir,
    ).snapshot()["source_health"]

    assert source_health == {
        "total": 2,
        "enabled_total": 1,
        "disabled": 1,
        "counts": {"healthy": 1},
    }


def test_status_snapshot_never_rebuilds_the_shared_queue_schema(
    tmp_path: Path,
    monkeypatch,
) -> None:
    settings = _settings(tmp_path)
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    monkeypatch.setattr(
        operations_status,
        "inspect_status",
        lambda label: {
            "installed": True,
            "loaded": True,
            "healthy": True,
            "state": "running",
        },
    )
    service = OperationsStatusService(settings, runs_dir=runs_dir)
    service.snapshot()

    statements: list[str] = []
    real_connect = sqlite3.connect

    def _tracing_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        connection = real_connect(*args, **kwargs)  # type: ignore[arg-type]
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(candidate_queue.sqlite3, "connect", _tracing_connect)
    service.snapshot()

    assert not any(
        "DROP INDEX" in statement or "DELETE FROM approved_candidates" in statement
        for statement in statements
    )


def test_http_surface_rejects_untrusted_host_and_sets_security_headers() -> None:
    class FakeStatus:
        def snapshot(self) -> dict[str, object]:
            return {"overall_state": "healthy"}

    server = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        operations._handler(FakeStatus(), port=0),  # type: ignore[arg-type]
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/healthz"
        with urllib.request.urlopen(url, timeout=2) as response:
            assert response.status == 200
            assert response.headers["Cache-Control"] == "no-store"
            assert response.headers["X-Frame-Options"] == "DENY"
            assert response.headers.get("Access-Control-Allow-Origin") is None

        request = urllib.request.Request(url, headers={"Host": "attacker.example"})
        try:
            urllib.request.urlopen(request, timeout=2)
        except urllib.error.HTTPError as exc:
            assert exc.code == 400
        else:
            raise AssertionError("untrusted Host header was accepted")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_launch_agent_label_is_threaded_from_the_command_line(
    tmp_path: Path,
    monkeypatch,
) -> None:
    settings = _settings(tmp_path)
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    inspected: list[str] = []

    def _record(label: str) -> dict[str, object]:
        inspected.append(label)
        return {"installed": True, "loaded": True, "healthy": True, "state": "running"}

    monkeypatch.setattr(operations_status, "inspect_status", _record)
    monkeypatch.setattr(operations, "get_settings", lambda: settings)

    default_args = operations.parse_args(["status", "--json"])
    assert default_args.launch_agent_label == (
        operations_status.DEFAULT_LAUNCH_AGENT_LABEL
    )

    operations.main(
        [
            "status",
            "--json",
            "--runs-dir",
            str(runs_dir),
            "--launch-agent-label",
            "com.alcarazattack.pipeline.youtube-to-tiktok",
        ]
    )

    # The other route runs under its own label, so the dashboard must be able to
    # watch that supervisor instead of the hardcoded one.
    assert inspected == ["com.alcarazattack.pipeline.youtube-to-tiktok"]


def test_dashboard_script_escapes_every_interpolated_value() -> None:
    script = operations.JS.decode("utf-8")

    assert "${text(" not in script
    assert "${x}" not in script
    for interpolation in (
        "${esc(label)}",
        "${esc(value)}",
        "${esc(x.timestamp)}",
        "${esc(x.stage)}",
        "${esc(x.outcome)}",
        "${esc(x)}",
    ):
        assert interpolation in script


def test_status_never_treats_an_audit_flag_as_product_eligibility(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Cross-platform Direct Post stays blocked regardless of account flags."""

    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    monkeypatch.setattr(
        operations_status,
        "inspect_status",
        lambda label: {
            "installed": True,
            "loaded": True,
            "healthy": True,
            "state": "running",
        },
    )

    unaudited = _settings(tmp_path).model_copy(
        update={
            "tiktok_publish_enabled": True,
            "tiktok_client_audited": False,
            "allow_public_posts": True,
        }
    )
    snapshot = OperationsStatusService(unaudited, runs_dir=runs_dir).snapshot()

    assert snapshot["safety"]["tiktok_public_ready"] is False
    assert snapshot["safety"]["tiktok_delivery_mode"] == "direct_blocked"
    assert "tiktok_direct_post_product_ineligible" in snapshot["alerts"]

    audited = unaudited.model_copy(
        update={
            "tiktok_client_audited": True,
            "tiktok_privacy_level": "PUBLIC_TO_EVERYONE",
        }
    )
    ready = OperationsStatusService(audited, runs_dir=runs_dir).snapshot()

    assert ready["safety"]["tiktok_public_ready"] is False
    assert "tiktok_direct_post_product_ineligible" in ready["alerts"]


def test_status_exposes_external_oauth_and_tiktok_operator_actions(
    tmp_path: Path,
    monkeypatch,
) -> None:
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    monkeypatch.setattr(
        operations_status,
        "inspect_status",
        lambda label: {
            "installed": True,
            "loaded": True,
            "healthy": True,
            "state": "running",
        },
    )
    blocked = _settings(tmp_path).model_copy(
        update={
            "mock_publisher": False,
            "oauth_refresh_enabled": True,
            "youtube_oauth_consent_in_production": False,
            "tiktok_publish_enabled": True,
            "tiktok_client_audited": False,
            "allow_public_posts": True,
        }
    )

    snapshot = OperationsStatusService(blocked, runs_dir=runs_dir).snapshot()
    blockers = {item["code"]: item for item in snapshot["operator_blockers"]}

    assert snapshot["schema_version"] == 19
    assert snapshot["subscribe_cue"]["status"] == "compliance_blocked"
    assert snapshot["safety"]["youtube_oauth_consent_in_production"] is False
    assert snapshot["safety"]["youtube_oauth_scope_verification_complete"] is False
    assert snapshot["safety"]["youtube_oauth_personal_use_only"] is False
    assert snapshot["safety"]["source_short_edit_rescue_enabled"] is False
    assert snapshot["safety"]["source_short_edit_rescue_min_seconds"] == 20
    assert "youtube_oauth_consent_not_in_production" in snapshot["alerts"]
    assert "tiktok_direct_post_product_ineligible" in snapshot["alerts"]
    assert set(blockers) == {
        "youtube_oauth_consent_not_in_production",
        "tiktok_direct_post_product_ineligible",
    }
    assert "Google Cloud Console" in blockers[
        "youtube_oauth_consent_not_in_production"
    ]["action"]
    assert "Content Posting API audit" in blockers[
        "tiktok_direct_post_product_ineligible"
    ]["action"]


def test_direct_post_blocker_does_not_clear_from_account_flags(
    tmp_path: Path,
) -> None:
    ready = _settings(tmp_path).model_copy(
        update={
            "mock_publisher": False,
            "oauth_refresh_enabled": True,
            "youtube_oauth_consent_in_production": True,
            "youtube_oauth_scope_verification_complete": True,
            "tiktok_publish_enabled": True,
            "tiktok_client_audited": True,
            "allow_public_posts": True,
            "tiktok_privacy_level": "PUBLIC_TO_EVERYONE",
        }
    )

    assert [item["code"] for item in operations_status.operator_blockers(ready)] == [
        "tiktok_direct_post_product_ineligible"
    ]


def test_scope_verification_is_distinct_from_google_production_status(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path).model_copy(
        update={
            "mock_publisher": False,
            "youtube_oauth_consent_in_production": True,
            "youtube_oauth_scope_verification_complete": False,
        }
    )

    blockers = operations_status.operator_blockers(settings)

    assert [item["code"] for item in blockers] == [
        "youtube_oauth_scope_verification_required"
    ]
    assert "docs/google-oauth-verification.md" in blockers[0]["action"]


def test_personal_use_does_not_report_inapplicable_scope_verification_action(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path).model_copy(
        update={
            "mock_publisher": False,
            "youtube_oauth_consent_in_production": True,
            "youtube_oauth_scope_verification_complete": False,
            "youtube_oauth_personal_use_only": True,
        }
    )

    blockers = operations_status.operator_blockers(settings)
    snapshot = OperationsStatusService(
        settings,
        runs_dir=tmp_path / "runs",
    ).snapshot()

    assert blockers == []
    assert snapshot["safety"]["youtube_oauth_personal_use_only"] is True
    assert snapshot["safety"]["youtube_oauth_scope_verification_complete"] is False
    assert snapshot["action_center"]["oauth_scope_verification_required"] is False


def test_public_youtube_reports_nonproduction_environment_blocker(tmp_path: Path) -> None:
    settings = _settings(tmp_path).model_copy(
        update={
            "mock_publisher": False,
            "environment": "development",
            "youtube_privacy_status": "public",
            "allow_public_posts": True,
        }
    )

    blockers = operations_status.operator_blockers(settings)

    assert blockers[0]["code"] == "public_posts_require_production_environment"
    assert "ENVIRONMENT=production" in blockers[0]["action"]


def test_status_alerts_when_enabled_watermark_canary_has_not_passed(
    tmp_path: Path,
    monkeypatch,
) -> None:
    policy_fingerprint = "c" * 64
    settings = _settings(tmp_path).model_copy(
        update={
            "source_watermark_canary_enabled": True,
            "source_watermark_canary_dir": tmp_path / "watermark-canary",
        }
    )
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    monkeypatch.setattr(
        operations_status,
        "inspect_status",
        lambda label: {
            "installed": True,
            "loaded": True,
            "healthy": True,
            "state": "running",
        },
    )

    missing = OperationsStatusService(settings, runs_dir=runs_dir).snapshot()

    assert missing["watermark_canary"] == {
        "enabled": True,
        "status": "missing",
        "checked_at": None,
        "elapsed_seconds": None,
        "source_mark_resolution": None,
        "policy_current": False,
        "fixture_count": None,
        "full_path_count": None,
        "detection_count": None,
        "negative_count": None,
    }
    assert "watermark_canary_not_ready" in missing["alerts"]

    monkeypatch.setattr(
        operations_status,
        "load_watermark_canary_result",
        lambda settings: {
            "status": "passed",
            "checked_at": "2026-09-06T12:00:00+00:00",
            "elapsed_seconds": 212.5,
            "source_mark_resolution": "repaired",
            "policy_fingerprint": policy_fingerprint,
            "fixture_count": 3,
            "full_path_count": 1,
            "detection_count": 1,
            "negative_count": 1,
            "source_sha256": "private-hash",
            "reason": "private detail",
        },
    )
    monkeypatch.setattr(
        operations_status,
        "watermark_repair_policy_fingerprint",
        lambda settings: policy_fingerprint,
    )
    passed = OperationsStatusService(settings, runs_dir=runs_dir).snapshot()

    assert passed["watermark_canary"] == {
        "enabled": True,
        "status": "passed",
        "checked_at": "2026-09-06T12:00:00+00:00",
        "elapsed_seconds": 212.5,
        "source_mark_resolution": "repaired",
        "policy_current": True,
        "fixture_count": 3,
        "full_path_count": 1,
        "detection_count": 1,
        "negative_count": 1,
    }
    assert "watermark_canary_not_ready" not in passed["alerts"]
    assert "private-hash" not in json.dumps(passed)
    assert "private detail" not in json.dumps(passed)


def test_render_alert_uses_only_events_from_the_current_canary_policy(
    tmp_path: Path,
    monkeypatch,
) -> None:
    policy_fingerprint = "c" * 64
    settings = _settings(tmp_path).model_copy(
        update={
            "source_watermark_canary_enabled": True,
            "source_watermark_canary_dir": tmp_path / "watermark-canary",
        }
    )
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    audit = AuditService(settings, runs_dir=runs_dir)
    for index in range(3):
        audit.record_event(
            f"old-{index}",
            "render_failed",
            stage="failed",
            payload={"error_message": "old renderer failure"},
        )
    monkeypatch.setattr(
        operations_status,
        "inspect_status",
        lambda label: {
            "installed": True,
            "loaded": True,
            "healthy": True,
            "state": "running",
        },
    )
    monkeypatch.setattr(
        operations_status,
        "watermark_repair_policy_fingerprint",
        lambda settings: policy_fingerprint,
    )
    epoch = datetime.now(timezone.utc) + timedelta(seconds=1)
    monkeypatch.setattr(
        operations_status,
        "load_watermark_canary_result",
        lambda settings: {
            "status": "passed",
            "checked_at": epoch.isoformat(),
            "policy_fingerprint": policy_fingerprint,
        },
    )

    historical = OperationsStatusService(settings, runs_dir=runs_dir).snapshot(
        now=epoch + timedelta(seconds=1)
    )

    assert historical["render"]["attempts"] == 3
    assert historical["render"]["active_attempts"] == 0
    assert historical["render"]["historical_attempts"] == 3
    assert "renders_failing" not in historical["alerts"]

    for index in range(2):
        event_dir = audit.runs_dir / f"current-{index}"
        event_dir.mkdir(mode=0o700)
        (event_dir / "events.jsonl").write_text(
            json.dumps(
                {
                    "timestamp": (epoch + timedelta(seconds=2 + index)).isoformat(),
                    "thread_id": f"current-{index}",
                    "event_type": "render_failed",
                    "stage": "failed",
                    "payload": {
                        "error_message": "current renderer failure",
                        "repair_policy_fingerprint": policy_fingerprint,
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
    current = OperationsStatusService(settings, runs_dir=runs_dir).snapshot(
        now=epoch + timedelta(seconds=10)
    )
    assert current["render"]["active_attempts"] == 2
    assert current["render"]["active_failed"] == 2
    assert current["render"]["historical_attempts"] == 3
    assert "renders_failing" in current["alerts"]


def test_draft_route_reports_inbox_completion_instead_of_audit(
    tmp_path: Path,
) -> None:
    draft = _settings(tmp_path).model_copy(
        update={
            "tiktok_publish_enabled": True,
            "tiktok_draft_route_enabled": True,
            "tiktok_client_audited": False,
        }
    )

    blockers = operations_status.operator_blockers(draft, tiktok_inbox_waiting=1)

    assert [item["code"] for item in blockers] == [
        "tiktok_inbox_completion_required"
    ]
    assert "Inbox notifications" in blockers[0]["action"]


def test_draft_route_does_not_request_completion_when_inbox_is_empty(
    tmp_path: Path,
) -> None:
    draft = _settings(tmp_path).model_copy(
        update={
            "tiktok_publish_enabled": True,
            "tiktok_draft_route_enabled": True,
        }
    )

    assert operations_status.operator_blockers(draft) == []


def test_status_reports_renders_that_are_failing(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """A render dying after every gate has passed is the most expensive loss
    in the pipeline and had no operational surface at all.

    Thirty percent of attempts were failing while the dashboard read healthy,
    because the funnel counts discovery and the publish ledger counts
    publishes, and a candidate dying between them appeared in neither.
    """

    settings = _settings(tmp_path)
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    audit = AuditService(settings, runs_dir=runs_dir)
    for index in range(3):
        audit.record_event(f"ok-{index}", "render_completed", stage="rendering")
    for index in range(2):
        audit.record_event(f"bad-{index}", "render_failed", stage="failed")
    monkeypatch.setattr(
        operations_status,
        "inspect_status",
        lambda label: {"installed": True, "loaded": True, "healthy": True,
                       "state": "running", "pid": 1, "plist": "/x"},
    )

    snapshot = OperationsStatusService(settings, runs_dir=runs_dir).snapshot()

    assert snapshot["render"]["attempts"] == 5
    assert snapshot["render"]["failed"] == 2
    assert snapshot["render"]["failure_share"] == 0.4
    assert "renders_failing" in snapshot["alerts"]


def test_status_reports_metadata_fallback_share(
    tmp_path: Path,
    monkeypatch,
) -> None:
    settings = _settings(tmp_path)
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    audit = AuditService(settings, runs_dir=runs_dir)
    fingerprint = operations_status.optimizer_metadata_policy_fingerprint()
    audit.record_event(
        "fallback",
        "optimize_completed",
        stage="rendering",
        payload={
            "metadata_grounded": False,
            "schema_repaired": True,
            "fallback_used": True,
            "fallback_reason": "regeneration_ungrounded",
            "generation_attempts": 2,
            "platform_rule_failures": [],
            "optimizer_policy_fingerprint": fingerprint,
        },
    )
    audit.record_event(
        "generated",
        "optimize_completed",
        stage="rendering",
        payload={
            "metadata_grounded": True,
            "schema_repaired": False,
            "fallback_used": False,
            "optimizer_policy_fingerprint": fingerprint,
        },
    )
    monkeypatch.setattr(
        operations_status,
        "inspect_status",
        lambda label: {
            "installed": True,
            "loaded": True,
            "healthy": True,
            "state": "running",
        },
    )

    metadata = OperationsStatusService(settings, runs_dir=runs_dir).snapshot()[
        "metadata"
    ]

    assert metadata == {
        "generated": 2,
        "fallback": 1,
        "fallback_share": 0.5,
        "schema_repaired": 1,
        "regenerated": 1,
        "fallback_reasons": {"regeneration_ungrounded": 1},
        "platform_rule_violations": 0,
        "policy_fingerprint": fingerprint,
        "historical_ignored": 0,
        "window_days": 7,
    }


def test_metadata_status_ignores_events_from_an_older_optimizer_policy(
    tmp_path: Path,
    monkeypatch,
) -> None:
    settings = _settings(tmp_path)
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    audit = AuditService(settings, runs_dir=runs_dir)
    fingerprint = operations_status.optimizer_metadata_policy_fingerprint()
    audit.record_event(
        "old-policy",
        "optimize_completed",
        stage="rendering",
        payload={"fallback_used": True},
    )
    audit.record_event(
        "current-policy",
        "optimize_completed",
        stage="rendering",
        payload={
            "fallback_used": False,
            "optimizer_policy_fingerprint": fingerprint,
        },
    )
    monkeypatch.setattr(
        operations_status,
        "inspect_status",
        lambda label: {
            "installed": True,
            "loaded": True,
            "healthy": True,
            "state": "running",
        },
    )

    metadata = OperationsStatusService(settings, runs_dir=runs_dir).snapshot()[
        "metadata"
    ]

    assert metadata["generated"] == 1
    assert metadata["fallback"] == 0
    assert metadata["historical_ignored"] == 1


def test_status_stays_quiet_when_renders_are_landing(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """The alert has to be worth reacting to, so an occasional loss is normal."""

    settings = _settings(tmp_path)
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    audit = AuditService(settings, runs_dir=runs_dir)
    for index in range(9):
        audit.record_event(f"ok-{index}", "render_completed", stage="rendering")
    audit.record_event("bad-0", "render_failed", stage="failed")
    monkeypatch.setattr(
        operations_status,
        "inspect_status",
        lambda label: {"installed": True, "loaded": True, "healthy": True,
                       "state": "running", "pid": 1, "plist": "/x"},
    )

    snapshot = OperationsStatusService(settings, runs_dir=runs_dir).snapshot()

    assert snapshot["render"]["failed"] == 1
    assert "renders_failing" not in snapshot["alerts"]


def test_render_status_excludes_test_events_and_old_history(
    tmp_path: Path,
    monkeypatch,
) -> None:
    settings = _settings(tmp_path)
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    audit = AuditService(settings, runs_dir=runs_dir)
    audit.record_event("local", "render_failed", stage="failed")
    audit.record_event("current", "render_completed", stage="rendering")
    old_dir = audit.runs_dir / "old-production-run"
    old_dir.mkdir(mode=0o700)
    (old_dir / "events.jsonl").write_text(
        json.dumps(
            {
                "timestamp": (datetime.now(timezone.utc) - timedelta(days=30)).isoformat(),
                "thread_id": "old-production-run",
                "event_type": "render_failed",
                "stage": "failed",
                "payload": {},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        operations_status,
        "inspect_status",
        lambda label: {
            "installed": True,
            "loaded": True,
            "healthy": True,
            "state": "running",
        },
    )

    snapshot = OperationsStatusService(settings, runs_dir=runs_dir).snapshot()

    assert snapshot["render"]["attempts"] == 1
    assert snapshot["render"]["failed"] == 0
    assert snapshot["render"]["window_days"] == 7


def test_render_status_names_the_latest_watermark_failure(
    tmp_path: Path,
    monkeypatch,
) -> None:
    settings = _settings(tmp_path)
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    AuditService(settings, runs_dir=runs_dir).record_event(
        "production-run",
        "render_failed",
        stage="failed",
        payload={
            "error_message": "clean-plate could not repair the source watermark",
            "source_mark_unrepairable": True,
        },
    )
    monkeypatch.setattr(
        operations_status,
        "inspect_status",
        lambda label: {
            "installed": True,
            "loaded": True,
            "healthy": True,
            "state": "running",
        },
    )

    snapshot = OperationsStatusService(settings, runs_dir=runs_dir).snapshot()

    assert snapshot["render"]["failure_categories"] == {
        "source_access": 0,
        "source_processing": 0,
        "render": 0,
        "watermark_removal": 1,
        "output_validation": 0,
    }
    assert snapshot["render"]["latest_failure"]["category"] == "watermark_removal"


def test_render_status_counts_legacy_completed_event_with_error_as_failure(
    tmp_path: Path,
    monkeypatch,
) -> None:
    settings = _settings(tmp_path)
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    AuditService(settings, runs_dir=runs_dir).record_event(
        "legacy-production-run",
        "render_completed",
        stage="failed",
        payload={"error_message": "Remotion render timed out"},
    )
    monkeypatch.setattr(
        operations_status,
        "inspect_status",
        lambda label: {
            "installed": True,
            "loaded": True,
            "healthy": True,
            "state": "running",
        },
    )

    snapshot = OperationsStatusService(settings, runs_dir=runs_dir).snapshot()

    assert snapshot["render"]["attempts"] == 1
    assert snapshot["render"]["failed"] == 1
    assert snapshot["render"]["failure_categories"] == {
        "source_access": 0,
        "source_processing": 0,
        "render": 1,
        "watermark_removal": 0,
        "output_validation": 0,
    }


def test_render_status_preserves_reported_failure_kind(
    tmp_path: Path,
    monkeypatch,
) -> None:
    settings = _settings(tmp_path)
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    AuditService(settings, runs_dir=runs_dir).record_event(
        "production-run",
        "render_failed",
        stage="failed",
        payload={
            "error_message": "Source host did not resolve",
            "failure_kind": "source_access",
        },
    )
    monkeypatch.setattr(
        operations_status,
        "inspect_status",
        lambda label: {
            "installed": True,
            "loaded": True,
            "healthy": True,
            "state": "running",
        },
    )

    snapshot = OperationsStatusService(settings, runs_dir=runs_dir).snapshot()

    assert snapshot["render"]["failure_categories"]["source_access"] == 1
    assert snapshot["render"]["failure_categories"]["render"] == 0
    assert snapshot["render"]["latest_failure"]["category"] == "source_access"


def test_status_surfaces_account_watermark_cleanup_quarantine(
    tmp_path: Path,
    monkeypatch,
) -> None:
    settings = _settings(tmp_path)
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    monkeypatch.setattr(
        operations_status,
        "inspect_status",
        lambda _label: {
            "installed": True,
            "loaded": True,
            "healthy": True,
            "state": "running",
        },
    )
    service = OperationsStatusService(settings, runs_dir=runs_dir)
    _canary, _epoch, fingerprint = service._watermark_canary_status()
    store = WatermarkQuarantineStore(settings, runs_dir=runs_dir)
    for number in range(settings.source_watermark_quarantine_failure_threshold):
        store.record_mechanical_failure(
            "licensed_source",
            policy_fingerprint=fingerprint,
            reason=f"failed QA {number}",
        )

    snapshot = service.snapshot()

    assert snapshot["watermark_cleanup"]["quarantined"] == 1
    assert "watermark_cleanup_quarantined" in snapshot["alerts"]


def test_status_reports_claude_api_spend(tmp_path: Path) -> None:
    from decimal import Decimal

    from operations import _api_spend_line
    from services.api_spend import RequestEstimate, ledger_from_settings

    settings = _settings(tmp_path)
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    empty = OperationsStatusService(settings, runs_dir=runs_dir).snapshot()["api_spend"]
    assert empty["state"] == "no_ledger"
    assert not settings.anthropic_spend_ledger_path.exists()

    ledger = ledger_from_settings(settings)
    held = ledger.reserve(RequestEstimate("claude-sonnet-5-5", 1, 1, Decimal("0.40")), run_id="a")
    ledger.settle_unknown(held, "timeout")
    ledger.reserve(RequestEstimate("claude-haiku-5-5", 1, 1, Decimal("0.10")), run_id="b")

    spend = OperationsStatusService(settings, runs_dir=runs_dir).snapshot()["api_spend"]
    assert spend["state"] == "ok"
    assert spend["spent_usd"] == "0.4000"
    assert spend["reserved_usd"] == "0.1000"
    assert spend["remaining_usd"] == "89.5000"
    assert "projected_month_end_usd" in spend
    line = _api_spend_line(spend)
    assert "$0.4000 spent" in line and "$89.5000 remaining" in line


def _not_loaded(label: str) -> dict[str, object]:
    return {"installed": False, "loaded": False, "healthy": False, "state": None}


def test_supervisor_under_systemd_is_not_reported_offline(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Regression: on the Linux VM the LaunchAgent check always read "not
    loaded", so the dashboard showed scheduler_offline for a running service."""

    import subprocess

    settings = _settings(tmp_path)
    (tmp_path / "runs").mkdir()
    monkeypatch.setattr(operations_status, "inspect_status", _not_loaded)
    monkeypatch.setattr(operations_status, "LAUNCHCTL_BIN", tmp_path / "no-launchctl")
    calls: list[list[str]] = []

    def fake_run(command, **kwargs):  # noqa: ANN001
        calls.append(command)
        return subprocess.CompletedProcess(
            command,
            0,
            stdout="LoadState=loaded\nActiveState=active\nSubState=running\nMainPID=4242\n",
            stderr="",
        )

    monkeypatch.setattr(operations_status.subprocess, "run", fake_run)

    snapshot = OperationsStatusService(settings, runs_dir=tmp_path / "runs").snapshot()

    assert calls[0][1:3] == ["show", "alcaraz-attack-pipeline.service"]
    assert snapshot["agent"]["healthy"] is True
    assert snapshot["agent"]["state"] == "running"
    assert "scheduler_offline" not in snapshot["alerts"]


def test_a_stopped_systemd_unit_is_still_offline(tmp_path: Path, monkeypatch) -> None:
    import subprocess

    monkeypatch.setattr(
        operations_status.subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(
            command,
            0,
            stdout="LoadState=loaded\nActiveState=inactive\nSubState=dead\nMainPID=0\n",
            stderr="",
        ),
    )

    status = operations_status.inspect_systemd_unit("alcaraz-attack-pipeline.service")

    assert status["installed"] is True
    assert status["loaded"] is False
    assert status["healthy"] is False


def test_systemd_is_not_consulted_where_launchd_exists(
    tmp_path: Path,
    monkeypatch,
) -> None:
    launchctl = tmp_path / "launchctl"
    launchctl.write_text("")
    monkeypatch.setattr(operations_status, "inspect_status", _not_loaded)
    monkeypatch.setattr(operations_status, "LAUNCHCTL_BIN", launchctl)

    def refuse(*args, **kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("systemctl must not run on a launchd host")

    monkeypatch.setattr(operations_status.subprocess, "run", refuse)

    service = OperationsStatusService(_settings(tmp_path), runs_dir=tmp_path)

    assert service._supervisor_status()["healthy"] is False
