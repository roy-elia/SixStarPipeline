"""Local JSONL audit logging for pipeline runs."""

from __future__ import annotations

import json
import hashlib
import os
import re
import shutil
import stat
import subprocess
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit, urlunsplit

import fcntl

from pydantic import BaseModel

from config import Settings, get_settings
from services.anthropic_key import redact_anthropic_keys
from services.checkpoint_security import (
    dedicated_storage_directory,
    ensure_dedicated_storage_directory,
    ensure_private_subdirectory,
    open_app_directory,
    open_private_file,
    secure_private_file,
)


SAFE_THREAD_ID_PATTERN = re.compile(r"[^A-Za-z0-9_.-]+")
SENSITIVE_KEY_PATTERN = re.compile(
    r"(?:authorization|cookie|credential|password|private.?key|secret|token)",
    re.IGNORECASE,
)
TELEGRAM_TOKEN_PATTERN = re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{20,}\b")
BEARER_PATTERN = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*")
URL_PATTERN = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)
WORKER_LOG_SUFFIX = ".log"
ROTATED_LOG_SUFFIX = ".1"
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_THREAD_ID_ARGUMENT_PATTERN = re.compile(
    r"(?:^|\s)--thread-id(?:=|\s+)([A-Za-z0-9_.-]+)(?:\s|$)"
)
_TERMINAL_RUN_STAGES = frozenset({"published", "failed", "rejected"})


def safe_thread_component(thread_id: str) -> str:
    """Return the single on-disk directory component for one thread id."""

    safe_thread_id = SAFE_THREAD_ID_PATTERN.sub("_", thread_id).strip("._")
    return safe_thread_id or "unknown"


def active_pipeline_thread_ids() -> frozenset[str] | None:
    """Return thread ids present in live process arguments, or None if unknown."""

    try:
        completed = subprocess.run(
            ["/bin/ps", "-axo", "command="],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return frozenset(
        match.group(1)
        for match in _THREAD_ID_ARGUMENT_PATTERN.finditer(completed.stdout)
    )


class AuditService:
    """Write per-thread event streams and latest-state snapshots to disk."""

    def __init__(
        self,
        settings: Settings | None = None,
        runs_dir: Path | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.configured_runs_dir = runs_dir or self.settings.audit_runs_dir
        self.runs_dir = dedicated_storage_directory(
            self.configured_runs_dir,
            "audit",
        )

    def record_event(
        self,
        thread_id: str,
        event_type: str,
        *,
        stage: str | None = None,
        payload: dict[str, Any] | None = None,
        state: Any | None = None,
    ) -> None:
        """Append one audit event and optionally refresh latest_state.json."""

        if not self.settings.audit_enabled:
            return

        run_dir = self._run_dir(thread_id)
        self._ensure_private_dir(run_dir)
        event = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "thread_id": thread_id,
            "event_type": event_type,
            "stage": stage,
            "payload": self._json_safe(payload or {}),
        }

        if state is not None:
            state_payload = self._json_safe(state)
            self.write_latest_state(thread_id, state_payload)
            if self.settings.audit_include_state_snapshots:
                event["state_snapshot"] = state_payload

        event_path = run_dir / "events.jsonl"
        serialized = self._bounded_event(event)
        with self._run_lock(run_dir):
            self._rotate_events_if_needed(event_path, len(serialized.encode("utf-8")) + 1)
            fd = open_private_file(
                event_path,
                os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                category="audit-run",
            )
            with os.fdopen(fd, "a", encoding="utf-8") as handle:
                handle.write(serialized + "\n")
                handle.flush()
                os.fsync(handle.fileno())

    def write_latest_state(self, thread_id: str, state: Any) -> None:
        """Atomically write the latest state snapshot for a run."""

        if not self.settings.audit_enabled:
            return

        run_dir = self._run_dir(thread_id)
        self._ensure_private_dir(run_dir)
        output_path = run_dir / "latest_state.json"
        self._write_private_json(output_path, self._json_safe(state))

    def write_run_metadata(self, thread_id: str, metadata: dict[str, Any]) -> None:
        """Write stable run metadata next to audit events."""

        if not self.settings.audit_enabled:
            return

        run_dir = self._run_dir(thread_id)
        self._ensure_private_dir(run_dir)
        self._write_private_json(run_dir / "run.json", self._json_safe(metadata))

    def prune_expired_runs(self) -> int:
        """Remove only recognizable expired run directories, never caches or ledgers."""

        root = self.runs_dir
        try:
            root_fd = open_app_directory(root, "audit")
        except (FileNotFoundError, PermissionError, ValueError):
            return 0
        cutoff = time.time() - (self.settings.audit_retention_days * 86_400)
        removed = 0
        try:
            for name in os.listdir(root_fd):
                if name.startswith(".") or os.sep in name:
                    continue
                candidate = root / name
                try:
                    candidate_fd = open_app_directory(candidate, "audit-run")
                except (FileNotFoundError, NotADirectoryError, PermissionError, ValueError):
                    continue
                try:
                    recognizable = self._recognizable_run(candidate_fd)
                    expired = os.fstat(candidate_fd).st_mtime < cutoff
                finally:
                    os.close(candidate_fd)
                if not recognizable or not expired:
                    continue
                shutil.rmtree(name, dir_fd=root_fd)
                removed += 1
            return removed
        finally:
            os.close(root_fd)

    def reconcile_stale_runs(
        self,
        *,
        active_thread_ids: frozenset[str],
        now: float | None = None,
    ) -> int:
        """Mark abandoned non-terminal snapshots failed without touching live runs."""

        if not self.settings.audit_enabled:
            return 0
        root = self.runs_dir
        try:
            names = os.listdir(root)
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            return 0
        cutoff = (time.time() if now is None else now) - (
            self.settings.audit_stale_run_grace_seconds
        )
        active_components = {
            safe_thread_component(thread_id) for thread_id in active_thread_ids
        }
        reconciled = 0
        for name in names:
            if name.startswith(".") or name in active_components or os.sep in name:
                continue
            run_dir = root / name
            latest_path = run_dir / "latest_state.json"
            events_path = run_dir / "events.jsonl"
            if latest_path.is_symlink() or not latest_path.is_file():
                continue
            try:
                newest_activity = max(
                    latest_path.stat().st_mtime,
                    events_path.stat().st_mtime if events_path.is_file() else 0.0,
                )
                if newest_activity >= cutoff:
                    continue
                with self._run_lock(run_dir):
                    newest_activity = max(
                        latest_path.stat().st_mtime,
                        events_path.stat().st_mtime if events_path.is_file() else 0.0,
                    )
                    if newest_activity >= cutoff:
                        continue
                    state = json.loads(latest_path.read_text(encoding="utf-8"))
                    prior_stage = str(state.get("current_stage", ""))
                    if prior_stage in _TERMINAL_RUN_STAGES:
                        continue
                    logs = state.get("logs")
                    if not isinstance(logs, list):
                        logs = []
                    state["current_stage"] = "failed"
                    state["logs"] = [
                        *logs[-499:],
                        "Run reconciled as failed after its worker exited without "
                        "recording a terminal state.",
                    ]
                    self._write_private_json(latest_path, self._json_safe(state))
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                continue
            self.record_event(
                thread_id=name,
                event_type="stale_run_reconciled",
                stage="failed",
                payload={"prior_stage": prior_stage},
            )
            reconciled += 1
        return reconciled

    def terminal_run_stages(self) -> dict[str, str]:
        """Return the durable terminal stage for each readable production run."""

        if not self.settings.audit_enabled:
            return {}
        try:
            run_dirs = [
                path
                for path in self.runs_dir.iterdir()
                if path.is_dir()
                and not path.is_symlink()
                and path.name != "local"
            ]
        except (FileNotFoundError, NotADirectoryError, PermissionError, OSError):
            return {}
        stages: dict[str, str] = {}
        for run_dir in run_dirs:
            latest_path = run_dir / "latest_state.json"
            if latest_path.is_symlink():
                continue
            try:
                state = json.loads(latest_path.read_text(encoding="utf-8"))
            except (
                FileNotFoundError,
                OSError,
                UnicodeDecodeError,
                json.JSONDecodeError,
            ):
                continue
            if not isinstance(state, dict):
                continue
            stage = str(state.get("current_stage") or "")
            if stage in _TERMINAL_RUN_STAGES:
                stages[run_dir.name] = stage
        return stages

    def rotate_worker_logs(self) -> int:
        """Bound the supervisor and LaunchAgent logs that no writer rotates itself.

        These files sit beside the audit tree rather than inside it, and launchd
        and the supervisor hold an append descriptor for the life of the worker,
        so the content is copied aside and the original truncated in place
        instead of being renamed out from under a live writer.
        """

        root = self.configured_runs_dir.expanduser()
        if root.is_symlink():
            raise ValueError("runs directory must not be a symlink")
        try:
            names = sorted(os.listdir(root))
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            return 0
        rotated = 0
        for name in names:
            if not name.endswith(WORKER_LOG_SUFFIX):
                continue
            path = root / name
            if path.is_symlink() or not path.is_file():
                continue
            if path.stat().st_size <= self.settings.audit_max_file_bytes:
                continue
            if self._rotate_log_in_place(path):
                rotated += 1
        return rotated

    @staticmethod
    def _rotate_log_in_place(path: Path) -> bool:
        try:
            fd = os.open(path, os.O_RDWR | _NOFOLLOW)
        except OSError:
            return False
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return False
            rotated_path = path.with_name(f"{path.name}{ROTATED_LOG_SUFFIX}")
            rotated_fd = os.open(
                rotated_path,
                os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _NOFOLLOW,
                0o600,
            )
            try:
                os.fchmod(rotated_fd, 0o600)
                offset = 0
                while True:
                    chunk = os.pread(fd, 1024 * 1024, offset)
                    if not chunk:
                        break
                    os.write(rotated_fd, chunk)
                    offset += len(chunk)
            finally:
                os.close(rotated_fd)
            os.ftruncate(fd, 0)
        except OSError:
            return False
        finally:
            os.close(fd)
        return True

    def _run_dir(self, thread_id: str) -> Path:
        ensure_dedicated_storage_directory(self.configured_runs_dir, "audit")
        return self.runs_dir / safe_thread_component(thread_id)

    def _ensure_private_dir(self, path: Path) -> None:
        ensure_private_subdirectory(
            self.runs_dir,
            path.name,
            parent_category="audit",
            category="audit-run",
        )

    @staticmethod
    def _write_private_json(path: Path, payload: Any) -> None:
        serialized = json.dumps(
            payload,
            indent=2,
            ensure_ascii=False,
            default=str,
        )
        AuditService._validate_optional_run_file(path)
        tmp_name = f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp"
        tmp_path = path.with_name(tmp_name)
        fd = open_private_file(
            tmp_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            category="audit-run",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(serialized)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
        except Exception:
            AuditService._unlink_run_file(tmp_path)
            raise
        try:
            directory_fd = open_app_directory(path.parent, "audit-run")
            try:
                os.replace(
                    tmp_name,
                    path.name,
                    src_dir_fd=directory_fd,
                    dst_dir_fd=directory_fd,
                )
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except Exception:
            AuditService._unlink_run_file(tmp_path)
            raise
        secure_private_file(path, category="audit-run")

    def _json_safe(self, value: Any, *, key: str | None = None) -> Any:
        if isinstance(value, BaseModel):
            return self._json_safe(
                value.model_dump(mode="json", exclude_computed_fields=True),
                key=key,
            )
        if isinstance(value, dict):
            sanitized: dict[str, Any] = {}
            for item_key, item in value.items():
                key_text = str(item_key)
                sanitized[key_text] = (
                    "[redacted]"
                    if SENSITIVE_KEY_PATTERN.search(key_text)
                    else self._json_safe(item, key=key_text)
                )
            return sanitized
        if isinstance(value, list):
            return [self._json_safe(item, key=key) for item in value]
        if isinstance(value, tuple):
            return [self._json_safe(item, key=key) for item in value]
        if isinstance(value, str):
            return self._redact_string(value)
        return value

    def _bounded_event(self, event: dict[str, Any]) -> str:
        serialized = json.dumps(event, ensure_ascii=False, default=str)
        byte_count = len(serialized.encode("utf-8"))
        if byte_count <= self.settings.audit_max_event_bytes:
            return serialized
        compact = {
            "timestamp": event.get("timestamp"),
            "thread_id": event.get("thread_id"),
            "event_type": event.get("event_type"),
            "stage": event.get("stage"),
            "payload": {
                "truncated": True,
                "original_bytes": byte_count,
                "sha256": hashlib.sha256(serialized.encode("utf-8")).hexdigest(),
            },
        }
        return json.dumps(compact, ensure_ascii=False)

    def _rotate_events_if_needed(self, path: Path, incoming_bytes: int) -> None:
        try:
            fd = open_private_file(path, os.O_RDONLY, category="audit-run")
        except FileNotFoundError:
            return
        try:
            current_size = os.fstat(fd).st_size
        finally:
            os.close(fd)
        if current_size + incoming_bytes <= self.settings.audit_max_file_bytes:
            return
        rotated = path.with_name("events.1.jsonl")
        self._unlink_run_file(rotated)
        directory_fd = open_app_directory(path.parent, "audit-run")
        try:
            os.replace(
                path.name,
                rotated.name,
                src_dir_fd=directory_fd,
                dst_dir_fd=directory_fd,
            )
        finally:
            os.close(directory_fd)
        secure_private_file(rotated, category="audit-run")

    @staticmethod
    @contextmanager
    def _run_lock(run_dir: Path) -> Iterator[None]:
        lock_path = run_dir / ".audit.lock"
        fd = open_private_file(
            lock_path,
            os.O_RDWR | os.O_CREAT,
            category="audit-run",
        )
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    @staticmethod
    def _unlink_run_file(path: Path) -> None:
        directory_fd = open_app_directory(path.parent, "audit-run")
        try:
            try:
                fd = open_private_file(path, os.O_RDONLY, category="audit-run")
            except FileNotFoundError:
                return
            else:
                os.close(fd)
            os.unlink(path.name, dir_fd=directory_fd)
        finally:
            os.close(directory_fd)

    @staticmethod
    def _validate_optional_run_file(path: Path) -> None:
        try:
            fd = open_private_file(path, os.O_RDONLY, category="audit-run")
        except FileNotFoundError:
            return
        os.close(fd)

    @staticmethod
    def _recognizable_run(directory_fd: int) -> bool:
        # Render outputs are never children of the audit tree - they live under
        # render_output_dir/<thread>/<render id>/ and are swept on their own
        # (much shorter) retention by the cache maintenance service.
        for filename in ("run.json", "events.jsonl", "latest_state.json"):
            try:
                metadata = os.stat(
                    filename,
                    dir_fd=directory_fd,
                    follow_symlinks=False,
                )
            except FileNotFoundError:
                continue
            if stat.S_ISREG(metadata.st_mode):
                return True
        return False

    @staticmethod
    def _redact_string(value: str) -> str:
        redacted = TELEGRAM_TOKEN_PATTERN.sub("[redacted-token]", value)
        redacted = redact_anthropic_keys(redacted)
        redacted = BEARER_PATTERN.sub("Bearer [redacted]", redacted)
        return URL_PATTERN.sub(
            lambda match: AuditService._redact_url(match.group(0)),
            redacted,
        )

    @staticmethod
    def _redact_url(value: str) -> str:
        """Drop credentials, query strings and fragments from one URL."""

        try:
            parsed = urlsplit(value)
            host = parsed.hostname
            port = parsed.port
        except ValueError:
            return value
        if not host:
            return value
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        if port is not None:
            host = f"{host}:{port}"
        return urlunsplit((parsed.scheme, host, parsed.path, "", ""))
