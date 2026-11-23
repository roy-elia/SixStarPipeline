"""Tests for local audit artifact logging."""

from __future__ import annotations

import json
import os
import stat
import time

import pytest

from config import Settings
from models import PipelineState, Platform
from services.audit import AuditService


def test_audit_service_writes_events_and_latest_state(tmp_path) -> None:
    settings = Settings(audit_enabled=True, audit_runs_dir=tmp_path, _env_file=None)
    service = AuditService(settings=settings)
    state = PipelineState(
        source_platform=Platform.TIKTOK,
        target_platform=Platform.YOUTUBE_SHORTS,
        target_accounts=["example_creator_i"],
    )

    service.record_event(
        thread_id="thread/with unsafe chars",
        event_type="pipeline_started",
        stage="discovery",
        payload={"hello": "world"},
        state=state,
    )

    run_dir = service.runs_dir / "thread_with_unsafe_chars"
    events = [
        json.loads(line)
        for line in (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    latest_state = json.loads(
        (run_dir / "latest_state.json").read_text(encoding="utf-8")
    )

    assert events[0]["event_type"] == "pipeline_started"
    assert events[0]["payload"] == {"hello": "world"}
    assert "state_snapshot" not in events[0]
    assert latest_state["current_stage"] == "discovery"
    assert latest_state["target_accounts"] == ["example_creator_i"]
    assert stat.S_IMODE(run_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(service.runs_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE((run_dir / "events.jsonl").stat().st_mode) == 0o600
    assert stat.S_IMODE((run_dir / "latest_state.json").stat().st_mode) == 0o600


def test_audit_service_respects_disabled_setting(tmp_path) -> None:
    settings = Settings(audit_enabled=False, audit_runs_dir=tmp_path, _env_file=None)
    service = AuditService(settings=settings)

    service.record_event(
        thread_id="disabled",
        event_type="noop",
        payload={"ignored": True},
    )

    assert not service.runs_dir.exists()


def test_audit_service_redacts_secrets_and_signed_url_queries(tmp_path) -> None:
    settings = Settings(audit_enabled=True, audit_runs_dir=tmp_path, _env_file=None)
    service = AuditService(settings=settings)
    service.record_event(
        thread_id="redaction",
        event_type="provider_error",
        payload={
            "authorization": "Bearer should-never-appear",
            "url": "https://cdn.example.com/video.mp4?signature=secret#fragment",
            "message": "bot token 123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef",
        },
    )

    serialized = (service.runs_dir / "redaction" / "events.jsonl").read_text(
        encoding="utf-8"
    )
    event = json.loads(serialized)
    assert "should-never-appear" not in serialized
    assert "signature=secret" not in serialized
    assert "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef" not in serialized
    assert event["payload"]["authorization"] == "[redacted]"
    assert event["payload"]["url"] == "https://cdn.example.com/video.mp4"


def test_audit_root_does_not_chmod_configured_parent(tmp_path) -> None:
    configured_parent = tmp_path / "shared-runs"
    configured_parent.mkdir(mode=0o755)
    configured_parent.chmod(0o755)
    settings = Settings(
        audit_enabled=True,
        audit_runs_dir=configured_parent,
        _env_file=None,
    )
    service = AuditService(settings=settings)

    service.record_event("thread", "started")

    assert stat.S_IMODE(configured_parent.stat().st_mode) == 0o755
    assert service.runs_dir.parent == configured_parent
    assert (service.runs_dir / ".app-storage").is_file()


def test_pruning_requires_marked_confined_run_directory(tmp_path) -> None:
    settings = Settings(
        audit_enabled=True,
        audit_runs_dir=tmp_path,
        audit_retention_days=1,
        _env_file=None,
    )
    service = AuditService(settings=settings)
    service.record_event("owned", "started")
    owned = service.runs_dir / "owned"

    rogue = service.runs_dir / "rogue"
    rogue.mkdir()
    (rogue / "events.jsonl").write_text("{}\n", encoding="utf-8")
    external = tmp_path / "external"
    external.mkdir()
    (external / ".app-storage").write_text(
        "alcaraz-attack-pipeline:audit-run:v1\n",
        encoding="ascii",
    )
    (external / "events.jsonl").write_text("{}\n", encoding="utf-8")
    (service.runs_dir / "escaped").symlink_to(external, target_is_directory=True)

    expired = time.time() - (3 * 86_400)
    os.utime(owned, (expired, expired))
    os.utime(rogue, (expired, expired))
    os.utime(external, (expired, expired))

    assert service.prune_expired_runs() == 1
    assert not owned.exists()
    assert rogue.exists()
    assert external.exists()


def test_pruning_refuses_unmarked_audit_root(tmp_path) -> None:
    settings = Settings(audit_enabled=True, audit_runs_dir=tmp_path, _env_file=None)
    service = AuditService(settings=settings)
    service.record_event("owned", "started")
    (service.runs_dir / ".app-storage").unlink()

    assert service.prune_expired_runs() == 0
    assert (service.runs_dir / "owned").exists()


def test_pruning_ignores_render_named_directory_without_run_artifacts(
    tmp_path,
) -> None:
    # Render outputs live under render_output_dir/<thread>/, never in the audit
    # tree, so a bare render-shaped directory here is not a recognizable run.
    settings = Settings(
        audit_enabled=True,
        audit_runs_dir=tmp_path,
        audit_retention_days=1,
        _env_file=None,
    )
    service = AuditService(settings=settings)
    service.record_event("owned", "started")
    stray = service.runs_dir / "remotion-abcdef123456"
    stray.mkdir()
    (stray / "remotion-abcdef123456.mp4").write_bytes(b"video")

    expired = time.time() - (3 * 86_400)
    os.utime(service.runs_dir / "owned", (expired, expired))
    os.utime(stray, (expired, expired))

    assert service.prune_expired_runs() == 1
    assert stray.exists()


def test_worker_logs_rotate_in_place_without_moving_the_live_inode(tmp_path) -> None:
    settings = Settings(
        audit_enabled=True,
        audit_runs_dir=tmp_path,
        audit_max_file_bytes=64 * 1024,
        _env_file=None,
    )
    service = AuditService(settings=settings)
    oversized = tmp_path / "com.alcarazattack.pipeline.stderr.log"
    oversized.write_bytes(b"e" * (70 * 1024))
    small = tmp_path / "telegram_feedback_worker.log"
    small.write_bytes(b"ok\n")
    # A launchd worker holds an append descriptor for its whole lifetime, so the
    # rotation has to leave that inode in place.
    handle = os.open(oversized, os.O_WRONLY | os.O_APPEND)

    try:
        assert service.rotate_worker_logs() == 1
        os.write(handle, b"still writing\n")
    finally:
        os.close(handle)

    rotated = tmp_path / "com.alcarazattack.pipeline.stderr.log.1"
    assert rotated.stat().st_size == 70 * 1024
    assert oversized.read_bytes() == b"still writing\n"
    assert stat.S_IMODE(rotated.stat().st_mode) == 0o600
    assert small.read_bytes() == b"ok\n"
    assert service.rotate_worker_logs() == 0


def test_audit_snapshot_rejects_symlink_target(tmp_path) -> None:
    settings = Settings(audit_enabled=True, audit_runs_dir=tmp_path, _env_file=None)
    service = AuditService(settings=settings)
    service.record_event("owned", "started")
    run_dir = service.runs_dir / "owned"
    external = tmp_path / "external.json"
    external.write_text("preserve me", encoding="utf-8")
    (run_dir / "latest_state.json").symlink_to(external)

    with pytest.raises(ValueError, match="symlink"):
        service.write_latest_state("owned", {"unsafe": True})

    assert external.read_text(encoding="utf-8") == "preserve me"
