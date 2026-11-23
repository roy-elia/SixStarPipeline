"""Redaction tests for strings written to the audit trail."""

from __future__ import annotations

import json
import os
import subprocess

from config import Settings
from services.audit import AuditService, active_pipeline_thread_ids


def test_embedded_url_loses_query_fragment_and_credentials() -> None:
    redacted = AuditService._redact_string(
        "RenderError: Client error for url "
        "'https://upload.example.com/v1/part?sig=secret#frag'"
    )

    assert redacted == (
        "RenderError: Client error for url 'https://upload.example.com/v1/part'"
    )


def test_every_url_in_one_message_is_redacted() -> None:
    redacted = AuditService._redact_string(
        "retry https://a.example.com/x?token=one then "
        "https://user:pass@b.example.com:8443/y?token=two"
    )

    assert redacted == (
        "retry https://a.example.com/x then https://b.example.com:8443/y"
    )


def test_standalone_url_redaction_is_unchanged() -> None:
    assert AuditService._redact_string(
        "https://cdn.example.com/video.mp4?signature=secret#fragment"
    ) == "https://cdn.example.com/video.mp4"


def test_non_url_text_is_left_intact() -> None:
    assert AuditService._redact_string(
        "Filtered 3 candidates below 50,000 views."
    ) == "Filtered 3 candidates below 50,000 views."


def test_stale_nonterminal_run_is_reconciled_but_active_run_is_not(tmp_path) -> None:
    settings = Settings(
        mock_mode=True,
        audit_runs_dir=tmp_path,
        audit_stale_run_grace_seconds=300,
        _env_file=None,
    )
    audit = AuditService(settings=settings, runs_dir=tmp_path)
    audit_root = audit.runs_dir
    for thread_id in ("abandoned", "active"):
        audit.record_event(
            thread_id=thread_id,
            event_type="revision_started",
            stage="revising",
            state={"current_stage": "revising", "logs": []},
        )
        old = 1_000.0
        os.utime(audit_root / thread_id / "latest_state.json", (old, old))
        os.utime(audit_root / thread_id / "events.jsonl", (old, old))

    count = audit.reconcile_stale_runs(
        active_thread_ids=frozenset({"active"}),
        now=2_000.0,
    )

    abandoned = json.loads(
        (audit_root / "abandoned" / "latest_state.json").read_text(encoding="utf-8")
    )
    active = json.loads(
        (audit_root / "active" / "latest_state.json").read_text(encoding="utf-8")
    )
    assert count == 1
    assert abandoned["current_stage"] == "failed"
    assert active["current_stage"] == "revising"
    assert "stale_run_reconciled" in (
        audit_root / "abandoned" / "events.jsonl"
    ).read_text(encoding="utf-8")

    assert audit.terminal_run_stages() == {"abandoned": "failed"}


def test_active_thread_ids_are_read_from_process_arguments(monkeypatch) -> None:
    completed = subprocess.CompletedProcess(
        args=[],
        returncode=0,
        stdout=(
            "python scheduler.py -- --thread-id cycle-123\n"
            "python approval_worker.py --thread-id=approval.456\n"
        ),
        stderr="",
    )
    monkeypatch.setattr(subprocess, "run", lambda *_args, **_kwargs: completed)

    assert active_pipeline_thread_ids() == frozenset({"cycle-123", "approval.456"})
