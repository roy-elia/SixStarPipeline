"""Tests for publication-window dispatch of approved candidates."""

from __future__ import annotations

from datetime import datetime, time, timezone
from pathlib import Path
from types import SimpleNamespace

from config import Settings
from models import Platform

import publish_queue_worker
import scheduler


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        mock_mode=True,
        candidate_queue_enabled=True,
        candidate_queue_path=tmp_path / "candidate_queue.sqlite",
        scheduler_posting_window_enabled=True,
        scheduler_timezone="Asia/Nicosia",
        scheduler_posting_window_start="17:00",
        scheduler_posting_window_end="20:00",
        _env_file=None,
    )


def test_dispatcher_does_nothing_before_publication_window(
    tmp_path: Path,
    monkeypatch,
) -> None:
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    monkeypatch.setattr(
        publish_queue_worker,
        "get_settings",
        lambda: _settings(tmp_path),
    )

    result = publish_queue_worker.main(
        ["--destination", "youtube_shorts", "--runs-dir", str(runs_dir)],
        now=datetime(2026, 7, 26, 10, 0, tzinfo=timezone.utc),
        runner=lambda command, timeout, grace: 99,
    )

    assert result == 0


def test_dispatcher_uses_the_local_weekday_publication_window(
    tmp_path: Path,
    monkeypatch,
) -> None:
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    settings = Settings(
        mock_mode=True,
        candidate_queue_enabled=True,
        candidate_queue_path=tmp_path / "candidate_queue.sqlite",
        scheduler_posting_window_enabled=True,
        scheduler_timezone="America/Toronto",
        scheduler_posting_window_start="08:00",
        scheduler_posting_window_end="14:00",
        scheduler_posting_windows_by_weekday={
            "mon": (time(10, 0), time(11, 0)),
        },
        _env_file=None,
    )
    monkeypatch.setattr(
        publish_queue_worker,
        "get_settings",
        lambda: settings,
    )

    result = publish_queue_worker.main(
        ["--destination", "youtube_shorts", "--runs-dir", str(runs_dir)],
        # Monday 11:30 Montreal: inside the global fallback, outside Monday.
        now=datetime(2026, 7, 13, 15, 30, tzinfo=timezone.utc),
        runner=lambda command, timeout, grace: 99,
    )

    assert result == 0


def test_dispatcher_claims_and_resumes_exact_queued_thread(
    tmp_path: Path,
    monkeypatch,
) -> None:
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    checkpoint = tmp_path / "checkpoints.sqlite"
    candidate = SimpleNamespace(
        candidate_id="a" * 64,
        thread_id="thread-queued",
        checkpoint_db=checkpoint,
        runs_dir=runs_dir,
        state="publishing",
    )
    observed: dict[str, object] = {}

    class FakeLedger:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def successful_publish_count(self, **_kwargs) -> int:
            return 0

    class FakeQueue:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def prune_expired(self, **_kwargs) -> int:
            return 0

        def claim_next(self, destination: Platform, **_kwargs):
            observed["destination"] = destination
            return candidate

        def get_for_thread(self, thread_id: str):
            observed["thread_id"] = thread_id
            return SimpleNamespace(state="published")

        def mark_failed(self, *_args, **_kwargs) -> None:
            raise AssertionError("successful dispatch marked the candidate failed")

    def runner(command, timeout: float, grace: float) -> int:
        observed["command"] = tuple(command)
        observed["timeout"] = timeout
        observed["grace"] = grace
        return 0

    monkeypatch.setattr(
        publish_queue_worker,
        "get_settings",
        lambda: _settings(tmp_path),
    )
    monkeypatch.setattr(publish_queue_worker, "PublishLedger", FakeLedger)
    monkeypatch.setattr(publish_queue_worker, "CandidateQueue", FakeQueue)

    result = publish_queue_worker.main(
        [
            "--destination",
            "youtube_shorts",
            "--runs-dir",
            str(runs_dir),
            "--timeout",
            "120",
        ],
        now=datetime(2026, 7, 26, 15, 30, tzinfo=timezone.utc),
        runner=runner,
    )

    command = observed["command"]
    assert result == 0
    assert observed["destination"] == Platform.YOUTUBE_SHORTS
    assert command[1] == str(publish_queue_worker.APPROVAL_WORKER)
    assert command[command.index("--thread-id") + 1] == "thread-queued"
    assert "--resume-queued" in command


def _dispatch_failure(
    tmp_path: Path,
    monkeypatch,
    *,
    exit_code: int,
    attempts: int,
) -> list[str]:
    """Run one failing dispatch and return the recorded terminal failures."""

    runs_dir = tmp_path / "runs"
    runs_dir.mkdir(exist_ok=True)
    candidate = SimpleNamespace(
        candidate_id="c" * 64,
        thread_id="thread-transient",
        checkpoint_db=tmp_path / "checkpoints.sqlite",
        runs_dir=runs_dir,
        state="publishing",
        attempts=attempts,
    )
    failures: list[str] = []

    class FakeLedger:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def successful_publish_count(self, **_kwargs) -> int:
            return 0

    class FakeQueue:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def prune_expired(self, **_kwargs) -> int:
            return 0

        def claim_next(self, destination: Platform, **_kwargs):
            return candidate

        def get_for_thread(self, thread_id: str):
            return candidate

        def mark_failed(self, _candidate_id: str, error_type: str) -> None:
            failures.append(error_type)

    monkeypatch.setattr(
        publish_queue_worker,
        "get_settings",
        lambda: _settings(tmp_path),
    )
    monkeypatch.setattr(publish_queue_worker, "PublishLedger", FakeLedger)
    monkeypatch.setattr(publish_queue_worker, "CandidateQueue", FakeQueue)

    result = publish_queue_worker.main(
        [
            "--destination",
            "youtube_shorts",
            "--runs-dir",
            str(runs_dir),
            "--timeout",
            "120",
        ],
        now=datetime(2026, 7, 26, 15, 30, tzinfo=timezone.utc),
        runner=lambda command, timeout, grace: exit_code,
    )

    assert result == publish_queue_worker.EXIT_WORKER_FAILURE
    return failures


def test_transient_failure_keeps_the_approved_candidate_publishable(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    for exit_code in sorted(publish_queue_worker.TRANSIENT_EXIT_CODES):
        failures = _dispatch_failure(
            tmp_path,
            monkeypatch,
            exit_code=exit_code,
            attempts=1,
        )
        assert failures == []

    assert "retryable_failure" in capsys.readouterr().err


def test_transient_failures_stop_at_the_attempt_ceiling(
    tmp_path: Path,
    monkeypatch,
) -> None:
    failures = _dispatch_failure(
        tmp_path,
        monkeypatch,
        exit_code=publish_queue_worker.EXIT_TRANSIENT_ERROR,
        attempts=publish_queue_worker.MAX_PUBLISH_ATTEMPTS,
    )

    assert failures == [
        f"worker_exit_{publish_queue_worker.EXIT_TRANSIENT_ERROR}"
    ]


def test_content_failure_is_still_terminal_on_the_first_attempt(
    tmp_path: Path,
    monkeypatch,
) -> None:
    failures = _dispatch_failure(tmp_path, monkeypatch, exit_code=21, attempts=1)

    assert failures == ["worker_exit_21"]


def test_transient_exit_code_matches_the_approval_worker() -> None:
    import approval_worker

    assert (
        publish_queue_worker.EXIT_TRANSIENT_ERROR
        == approval_worker.EXIT_TRANSIENT_ERROR
    )


def test_dispatcher_default_runner_launches_the_approval_worker(
    tmp_path: Path,
    monkeypatch,
) -> None:
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    candidate = SimpleNamespace(
        candidate_id="b" * 64,
        thread_id="thread-default-runner",
        checkpoint_db=tmp_path / "checkpoints.sqlite",
        runs_dir=runs_dir,
        state="publishing",
    )
    launched: dict[str, object] = {}

    class FakeLedger:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def successful_publish_count(self, **_kwargs) -> int:
            return 0

    class FakeQueue:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def prune_expired(self, **_kwargs) -> int:
            return 0

        def claim_next(self, destination: Platform, **_kwargs):
            return candidate

        def get_for_thread(self, thread_id: str):
            return SimpleNamespace(state="published")

        def mark_failed(self, *_args, **_kwargs) -> None:
            raise AssertionError("successful dispatch marked the candidate failed")

    class LaunchedProcess:
        @staticmethod
        def wait(*, timeout: float) -> int:
            launched["timeout"] = timeout
            return 0

    def fake_popen(command, **_kwargs):
        launched["command"] = tuple(command)
        return LaunchedProcess()

    monkeypatch.setattr(
        publish_queue_worker,
        "get_settings",
        lambda: _settings(tmp_path),
    )
    monkeypatch.setattr(publish_queue_worker, "PublishLedger", FakeLedger)
    monkeypatch.setattr(publish_queue_worker, "CandidateQueue", FakeQueue)
    monkeypatch.setattr(scheduler.subprocess, "Popen", fake_popen)

    # No runner override: the shipped default must satisfy run_subprocess.
    result = publish_queue_worker.main(
        [
            "--destination",
            "youtube_shorts",
            "--runs-dir",
            str(runs_dir),
            "--timeout",
            "120",
        ],
        now=datetime(2026, 7, 26, 15, 30, tzinfo=timezone.utc),
    )

    assert result == 0
    assert launched["timeout"] == 120
    assert str(publish_queue_worker.APPROVAL_WORKER) in launched["command"]
