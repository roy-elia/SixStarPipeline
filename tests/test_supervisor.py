"""Hermetic tests for unattended scheduler-to-approval orchestration."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import approval_worker
import scheduler
import supervisor
from config import Settings


def _config(tmp_path: Path, **overrides: object) -> supervisor.SupervisorConfig:
    values: dict[str, object] = {
        "once": True,
        "dry_run": False,
        "interval_seconds": 3600,
        "jitter_seconds": 0,
        "pipeline_timeout_seconds": 30,
        "approval_timeout_seconds": 60,
        "terminate_grace_seconds": 2,
        "lock_path": tmp_path / "supervisor.lock",
        "scheduler_lock_path": tmp_path / "scheduler.lock",
        "pipeline_args": (
            "--accounts",
            "example_creator_b",
            "--runs-dir",
            str(tmp_path / "runs"),
            "--checkpoint-db",
            str(tmp_path / "checkpoint.sqlite"),
        ),
        "feedback_worker_enabled": False,
    }
    values.update(overrides)
    return supervisor.SupervisorConfig(**values)


def test_build_cycle_commands_binds_one_unique_thread(tmp_path: Path) -> None:
    commands = supervisor.build_cycle_commands(
        _config(tmp_path),
        thread_id="thread-safe-1",
    )

    assert commands.scheduler[:2] == (sys.executable, str(supervisor.SCHEDULER_SCRIPT))
    assert commands.approval[:2] == (
        sys.executable,
        str(supervisor.APPROVAL_WORKER_SCRIPT),
    )
    assert commands.scheduler.count("thread-safe-1") == 1
    assert commands.approval.count("thread-safe-1") == 1
    assert "--if-pending" in commands.approval
    assert str((tmp_path / "checkpoint.sqlite").resolve()) in commands.approval
    assert str((tmp_path / "runs").resolve()) in commands.approval


def test_candidate_queue_dispatches_before_new_discovery(tmp_path: Path) -> None:
    calls: list[tuple[str, ...]] = []

    def run(command: object, timeout: float, grace: float) -> int:
        calls.append(tuple(command))
        return 0

    config = _config(tmp_path, candidate_queue_enabled=True)
    commands = supervisor.build_cycle_commands(config, thread_id="queued-thread")
    result = supervisor.run_supervised_cycle(
        config,
        run=run,
        thread_id="queued-thread",
    )

    assert commands.queue_dispatch is not None
    assert commands.queue_dispatch[1] == str(supervisor.PUBLISH_QUEUE_WORKER_SCRIPT)
    assert commands.queue_dispatch[
        commands.queue_dispatch.index("--destination") + 1
    ] == "tiktok"
    assert result == 0
    assert calls[0][1] == str(supervisor.PUBLISH_QUEUE_WORKER_SCRIPT)
    assert calls[1][1] == str(supervisor.SCHEDULER_SCRIPT)
    assert calls[2][1] == str(supervisor.APPROVAL_WORKER_SCRIPT)


def test_tiktok_handoff_status_refresh_runs_before_new_discovery(tmp_path: Path) -> None:
    calls: list[tuple[str, ...]] = []

    def run(command: object, timeout: float, grace: float) -> int:
        calls.append(tuple(command))
        return 0

    config = _config(tmp_path, tiktok_handoff_status_enabled=True)
    commands = supervisor.build_cycle_commands(config, thread_id="handoff-thread")
    result = supervisor.run_supervised_cycle(
        config,
        run=run,
        thread_id="handoff-thread",
    )

    assert commands.tiktok_handoff is not None
    assert commands.tiktok_handoff[1] == str(supervisor.TIKTOK_HANDOFF_WORKER_SCRIPT)
    assert result == 0
    assert calls[0][1] == str(supervisor.TIKTOK_HANDOFF_WORKER_SCRIPT)
    assert calls[1][1] == str(supervisor.SCHEDULER_SCRIPT)


def test_queue_dispatch_runs_before_source_health_and_discovery(
    tmp_path: Path,
) -> None:
    calls: list[tuple[str, ...]] = []

    def run(command: object, timeout: float, grace: float) -> int:
        calls.append(tuple(command))
        return 0

    config = _config(
        tmp_path,
        source_registry_enabled=True,
        candidate_queue_enabled=True,
        pipeline_args=(
            "--route",
            "tiktok_to_youtube",
            "--discovery-mode",
            "profiles",
            "--accounts",
            "example_creator_b",
            "example_creator_d",
            "--runs-dir",
            str(tmp_path / "runs"),
            "--checkpoint-db",
            str(tmp_path / "checkpoint.sqlite"),
        ),
    )
    commands = supervisor.build_cycle_commands(config, thread_id="health-thread")
    result = supervisor.run_supervised_cycle(
        config,
        run=run,
        thread_id="health-thread",
    )

    assert result == 0
    assert commands.source_health is not None
    assert calls[0][1] == str(supervisor.PUBLISH_QUEUE_WORKER_SCRIPT)
    assert calls[1][1] == str(supervisor.SOURCE_HEALTH_WORKER_SCRIPT)
    assert calls[2][1] == str(supervisor.SCHEDULER_SCRIPT)
    assert calls[3][1] == str(supervisor.APPROVAL_WORKER_SCRIPT)


def test_prospect_refresh_runs_before_health_and_never_blocks_existing_sources(
    tmp_path: Path,
) -> None:
    calls: list[tuple[str, ...]] = []
    results = iter((1, 0, 0, 0))
    alerts: list[tuple[str, str]] = []

    def run(command: object, timeout: float, grace: float) -> int:
        calls.append(tuple(command))
        return next(results)

    config = _config(
        tmp_path,
        source_registry_enabled=True,
        source_prospect_refresh_enabled=True,
        pipeline_args=(
            "--route",
            "tiktok_to_youtube",
            "--discovery-mode",
            "profiles",
            "--accounts",
            "example_creator_e",
            "--runs-dir",
            str(tmp_path / "runs"),
            "--checkpoint-db",
            str(tmp_path / "checkpoint.sqlite"),
        ),
    )

    result = supervisor.run_supervised_cycle(
        config,
        run=run,
        notify=lambda kind, message: alerts.append((kind, message)),
        thread_id="prospect-thread",
    )

    assert result == 0
    assert calls[0][1] == str(supervisor.SOURCE_PROSPECT_WORKER_SCRIPT)
    assert calls[1][1] == str(supervisor.SOURCE_HEALTH_WORKER_SCRIPT)
    assert calls[2][1] == str(supervisor.SCHEDULER_SCRIPT)
    assert calls[3][1] == str(supervisor.APPROVAL_WORKER_SCRIPT)
    assert alerts == [
        (
            "error",
            "Source prospect refresh failed; existing rights-cleared sources "
            "will continue through the normal health and discovery cycle.",
        )
    ]


def test_oauth_health_runs_before_source_health_and_blocks_on_failure(
    tmp_path: Path,
) -> None:
    calls: list[tuple[str, ...]] = []
    alerts: list[tuple[str, str]] = []

    def run(command: object, timeout: float, grace: float) -> int:
        call = tuple(command)
        calls.append(call)
        if call[1] == str(supervisor.YOUTUBE_OAUTH_HEALTH_WORKER_SCRIPT):
            return supervisor.EXIT_OAUTH_UNHEALTHY_ALERT
        pytest.fail("OAuth failure must stop later workers")

    result = supervisor.run_supervised_cycle(
        _config(
            tmp_path,
            youtube_oauth_health_enabled=True,
            source_registry_enabled=True,
            pipeline_args=(
                "--route",
                "tiktok_to_youtube",
                "--accounts",
                "example_creator_d",
            ),
        ),
        run=run,
        notify=lambda kind, message: alerts.append((kind, message)),
        thread_id="oauth-failure",
    )

    assert result == scheduler.EXIT_PIPELINE_ERROR
    assert len(calls) == 1
    assert calls[0][1] == str(supervisor.YOUTUBE_OAUTH_HEALTH_WORKER_SCRIPT)
    assert alerts and alerts[0][0] == "error"


def test_no_active_sources_skip_discovery_and_notify(tmp_path: Path) -> None:
    alerts: list[tuple[str, str]] = []

    result = supervisor.run_supervised_cycle(
        _config(
            tmp_path,
            source_registry_enabled=True,
            pipeline_args=(
                "--route",
                "tiktok_to_youtube",
                "--accounts",
                "example_creator_d",
            ),
        ),
        run=lambda command, timeout, grace: supervisor.EXIT_NO_ACTIVE_SOURCES,
        notify=lambda kind, message: alerts.append((kind, message)),
        thread_id="no-sources",
    )

    assert result == supervisor.EXIT_NO_ACTIVE_SOURCES
    assert alerts and alerts[0][0] == "no_suitable_video"
    # A source outage is not content exhaustion, so it must not back the
    # supervisor off as if discovery had run and found nothing.
    assert supervisor._next_no_candidate_streak(
        3,
        supervisor.EXIT_NO_ACTIVE_SOURCES,
    ) == 0


def test_unhealthy_sources_still_publish_approved_candidates(tmp_path: Path) -> None:
    calls: list[tuple[str, ...]] = []

    def run(command: object, timeout: float, grace: float) -> int:
        call = tuple(command)
        calls.append(call)
        if call[1] == str(supervisor.SOURCE_HEALTH_WORKER_SCRIPT):
            return supervisor.EXIT_NO_ACTIVE_SOURCES
        return 0

    result = supervisor.run_supervised_cycle(
        _config(
            tmp_path,
            source_registry_enabled=True,
            candidate_queue_enabled=True,
            pipeline_args=(
                "--route",
                "tiktok_to_youtube",
                "--accounts",
                "example_creator_d",
            ),
        ),
        run=run,
        thread_id="queue-despite-sources",
    )

    assert result == supervisor.EXIT_NO_ACTIVE_SOURCES
    assert [call[1] for call in calls] == [
        str(supervisor.PUBLISH_QUEUE_WORKER_SCRIPT),
        str(supervisor.SOURCE_HEALTH_WORKER_SCRIPT),
    ]


def test_no_candidate_backoff_is_exponential_bounded_and_resets(
    tmp_path: Path,
) -> None:
    config = _config(
        tmp_path,
        interval_seconds=900,
        jitter_seconds=60,
        no_candidate_backoff_enabled=True,
        no_candidate_max_backoff_seconds=7200,
    )

    assert supervisor._next_cycle_delay(
        config,
        consecutive_no_candidate_cycles=1,
        jitter=0,
    ) == 900
    assert supervisor._next_cycle_delay(
        config,
        consecutive_no_candidate_cycles=2,
        jitter=0,
    ) == 1800
    assert supervisor._next_cycle_delay(
        config,
        consecutive_no_candidate_cycles=3,
        jitter=0,
    ) == 3600
    assert supervisor._next_cycle_delay(
        config,
        consecutive_no_candidate_cycles=4,
        jitter=0,
    ) == 7200
    assert supervisor._next_cycle_delay(
        config,
        consecutive_no_candidate_cycles=10,
        jitter=0,
    ) == 7200
    assert supervisor._next_no_candidate_streak(
        3,
        scheduler.EXIT_PIPELINE_NO_SUITABLE_VIDEO,
    ) == 4
    assert supervisor._next_no_candidate_streak(4, 0) == 0


def test_no_candidate_backoff_can_be_disabled(tmp_path: Path) -> None:
    config = _config(
        tmp_path,
        interval_seconds=900,
        jitter_seconds=0,
        no_candidate_backoff_enabled=False,
        no_candidate_max_backoff_seconds=7200,
    )

    assert supervisor._next_cycle_delay(
        config,
        consecutive_no_candidate_cycles=20,
        jitter=0,
    ) == 900


def test_no_candidate_backoff_resets_when_binding_reason_changes(
    tmp_path: Path,
) -> None:
    config = _config(
        tmp_path,
        interval_seconds=900,
        jitter_seconds=0,
        no_candidate_backoff_enabled=True,
        no_candidate_max_backoff_seconds=7200,
    )

    streak = supervisor._next_no_candidate_streak(
        4,
        scheduler.EXIT_PIPELINE_NO_SUITABLE_VIDEO,
        previous_reason="already_used",
        current_reason="duration_too_short",
    )

    assert streak == 1
    assert supervisor._next_cycle_delay(
        config,
        consecutive_no_candidate_cycles=4,
        jitter=0,
        tournament_activity_high=True,
    ) == 900


def test_pipeline_failure_delay_depends_on_stable_failure_code(tmp_path: Path) -> None:
    config = _config(
        tmp_path,
        interval_seconds=900,
        jitter_seconds=0,
        no_candidate_max_backoff_seconds=7200,
    )

    assert supervisor._next_cycle_delay(
        config,
        consecutive_no_candidate_cycles=0,
        failure_code="renderer_dependency_missing",
        jitter=0,
    ) == 7200
    assert supervisor._next_cycle_delay(
        config,
        consecutive_no_candidate_cycles=0,
        failure_code="renderer_timeout",
        jitter=0,
    ) == 1800


def test_sigterm_handler_routes_through_cleanup() -> None:
    with pytest.raises(KeyboardInterrupt):
        supervisor._raise_keyboard_interrupt(15, None)


@pytest.mark.parametrize(
    "pipeline_args",
    [
        ("--accounts", "example_creator_b", "--thread-id", "fixed"),
        ("--accounts", "example_creator_b", "--thread-id=fixed"),
    ],
)
def test_supervisor_rejects_operator_supplied_thread_ids(
    tmp_path: Path,
    pipeline_args: tuple[str, ...],
) -> None:
    with pytest.raises(ValueError, match="must not set --thread-id"):
        supervisor.build_cycle_commands(
            _config(tmp_path, pipeline_args=pipeline_args)
        )


def test_pipeline_failure_never_starts_approval(tmp_path: Path) -> None:
    calls: list[tuple[str, ...]] = []

    def run(command: object, timeout: float, grace: float) -> int:
        calls.append(tuple(command))
        return scheduler.EXIT_PIPELINE_ERROR

    result = supervisor.run_supervised_cycle(
        _config(tmp_path),
        run=run,
        thread_id="failed-thread",
    )

    assert result == scheduler.EXIT_PIPELINE_ERROR
    assert len(calls) == 1
    assert calls[0][1] == str(supervisor.SCHEDULER_SCRIPT)


def test_successful_discovery_starts_exact_approval_worker(tmp_path: Path) -> None:
    calls: list[tuple[str, ...]] = []

    def run(command: object, timeout: float, grace: float) -> int:
        call = tuple(command)
        calls.append(call)
        return 0

    result = supervisor.run_supervised_cycle(
        _config(tmp_path),
        run=run,
        thread_id="approved-thread",
    )

    assert result == 0
    assert len(calls) == 2
    assert calls[1][1] == str(supervisor.APPROVAL_WORKER_SCRIPT)
    assert "approved-thread" in calls[1]


def test_performance_sidecar_runs_first_and_never_blocks_pipeline(
    tmp_path: Path,
) -> None:
    calls: list[tuple[str, ...]] = []
    results = iter((1, 0, 0))
    alerts: list[tuple[str, str]] = []

    def run(command: object, timeout: float, grace: float) -> int:
        calls.append(tuple(command))
        return next(results)

    result = supervisor.run_supervised_cycle(
        _config(tmp_path, performance_worker_enabled=True),
        run=run,
        notify=lambda kind, message: alerts.append((kind, message)),
        thread_id="performance-thread",
    )

    assert result == 0
    assert calls[0][:3] == (
        sys.executable,
        str(supervisor.PERFORMANCE_WORKER_SCRIPT),
        "--once",
    )
    assert calls[1][1] == str(supervisor.SCHEDULER_SCRIPT)
    assert calls[2][1] == str(supervisor.APPROVAL_WORKER_SCRIPT)
    assert alerts == [
        (
            "error",
            "YouTube performance collection failed; the publishing cycle "
            "will continue without learned metrics.",
        )
    ]


def test_cadence_skip_without_pending_checkpoint_is_clean(tmp_path: Path) -> None:
    results = iter((0, supervisor.EXIT_NO_PENDING_APPROVAL))
    calls: list[tuple[str, ...]] = []

    def run(command: object, timeout: float, grace: float) -> int:
        calls.append(tuple(command))
        return next(results)

    assert supervisor.run_supervised_cycle(
        _config(tmp_path),
        run=run,
        thread_id="skipped-thread",
    ) == 0
    assert len(calls) == 2


def test_approval_failure_alerts_without_exposing_commands(tmp_path: Path) -> None:
    results = iter((0, scheduler.EXIT_TIMEOUT))
    alerts: list[tuple[str, str]] = []

    result = supervisor.run_supervised_cycle(
        _config(tmp_path),
        run=lambda command, timeout, grace: next(results),
        notify=lambda kind, message: alerts.append((kind, message)),
        thread_id="timeout-thread",
    )

    assert result == scheduler.EXIT_TIMEOUT
    assert alerts == [
        ("error", "Approval timed out for pipeline thread timeout-thread.")
    ]


def test_dry_run_never_starts_children(tmp_path: Path, capsys: object) -> None:
    def forbidden_run(command: object, timeout: float, grace: float) -> int:
        pytest.fail("dry run started a child")

    assert supervisor.run_supervised_cycle(
        _config(tmp_path, dry_run=True),
        run=forbidden_run,
        thread_id="dry-thread",
    ) == 0
    output = capsys.readouterr().out
    assert '"dry_run": true' in output
    assert "dry-thread" in output


def test_continuous_live_config_starts_feedback_worker() -> None:
    config = supervisor.SupervisorConfig(
        once=False,
        dry_run=False,
        interval_seconds=3600,
        jitter_seconds=0,
        pipeline_timeout_seconds=30,
        approval_timeout_seconds=60,
        terminate_grace_seconds=2,
        lock_path=Path("supervisor.lock"),
        scheduler_lock_path=Path("scheduler.lock"),
        pipeline_args=("--accounts", "example_creator_b"),
        feedback_worker_enabled=True,
    )

    assert supervisor.should_start_feedback_worker(config) is True
    assert supervisor.should_start_feedback_worker(
        supervisor.SupervisorConfig(**{**config.__dict__, "once": True})
    ) is False


def test_continuous_config_starts_dashboard_only_outside_once_mode() -> None:
    config = supervisor.SupervisorConfig(
        once=False,
        dry_run=False,
        interval_seconds=3600,
        jitter_seconds=0,
        pipeline_timeout_seconds=30,
        approval_timeout_seconds=60,
        terminate_grace_seconds=2,
        lock_path=Path("supervisor.lock"),
        scheduler_lock_path=Path("scheduler.lock"),
        pipeline_args=("--accounts", "example_creator_b"),
        feedback_worker_enabled=False,
        operations_dashboard_enabled=True,
    )

    assert supervisor.should_start_operations_dashboard(config) is True
    assert supervisor.should_start_operations_dashboard(
        supervisor.SupervisorConfig(**{**config.__dict__, "once": True})
    ) is False
    assert supervisor.should_start_feedback_worker(
        supervisor.SupervisorConfig(**{**config.__dict__, "dry_run": True})
    ) is False


def test_feedback_worker_uses_private_log_and_shell_free_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: dict[str, object] = {}

    class FakeProcess:
        pid = 4242

        def poll(self) -> int | None:
            return None

        def terminate(self) -> None:
            calls["terminated"] = True

        def wait(self, timeout: float | None = None) -> int:
            calls["wait_timeout"] = timeout
            return 0

        def kill(self) -> None:
            pytest.fail("feedback worker needed SIGKILL")

    def fake_popen(*args: object, **kwargs: object) -> FakeProcess:
        calls["args"] = args
        calls["kwargs"] = kwargs
        return FakeProcess()

    monkeypatch.setattr(supervisor.subprocess, "Popen", fake_popen)
    log_path = tmp_path / "feedback" / "worker.log"
    worker = supervisor.start_feedback_worker(log_path)
    try:
        kwargs = calls["kwargs"]
        assert isinstance(kwargs, dict)
        assert kwargs["shell"] is False
        assert kwargs["start_new_session"] is True
        assert kwargs["stdin"] is supervisor.subprocess.DEVNULL
        assert kwargs["stderr"] is supervisor.subprocess.STDOUT
        assert Path(kwargs["cwd"]) == supervisor.PROJECT_DIR
        assert tuple(calls["args"][0]) == (
            sys.executable,
            str(supervisor.FEEDBACK_WORKER_SCRIPT),
            "--lock-path",
            str(supervisor.DEFAULT_FEEDBACK_LOCK),
        )
        assert log_path.stat().st_mode & 0o777 == 0o600
    finally:
        worker.stop(2)

    assert calls["terminated"] is True


class _ExitedProcess:
    """A sidecar child that has already exited with a fixed status."""

    pid = 4242

    def __init__(self, returncode: int) -> None:
        self.returncode = returncode

    def poll(self) -> int | None:
        return self.returncode


def _exited_worker(returncode: int) -> supervisor.ManagedWorker:
    return supervisor.ManagedWorker(
        process=_ExitedProcess(returncode),
        log_handle=SimpleNamespace(close=lambda: None),
    )


def test_sidecar_restarts_are_counted_and_reported(
    monkeypatch: pytest.MonkeyPatch, capsys: object
) -> None:
    monkeypatch.setattr(
        supervisor,
        "start_feedback_worker",
        lambda log_path: _exited_worker(1),
    )

    worker = supervisor.ensure_feedback_worker(
        _exited_worker(1),
        log_path=Path("ignored.log"),
        terminate_grace_seconds=10,
    )
    replacement = supervisor.ensure_feedback_worker(
        worker,
        log_path=Path("ignored.log"),
        terminate_grace_seconds=10,
    )

    assert worker.restarts == 1
    assert replacement.restarts == 2
    assert '"restarts": 2' in capsys.readouterr().out


def test_orphaned_listener_is_reported_once_not_silently_respawned(
    monkeypatch: pytest.MonkeyPatch, capsys: object
) -> None:
    alerts: list[tuple[str, str]] = []
    monkeypatch.setattr(
        supervisor,
        "start_feedback_worker",
        lambda log_path: _exited_worker(supervisor.EXIT_ALREADY_RUNNING),
    )

    worker = supervisor.ensure_feedback_worker(
        _exited_worker(supervisor.EXIT_ALREADY_RUNNING),
        log_path=Path("ignored.log"),
        terminate_grace_seconds=10,
        notify=lambda kind, message: alerts.append((kind, message)),
    )
    supervisor.ensure_feedback_worker(
        worker,
        log_path=Path("ignored.log"),
        terminate_grace_seconds=10,
        notify=lambda kind, message: alerts.append((kind, message)),
    )

    assert worker.blocked_reason == "already_running_elsewhere"
    assert "already_running_elsewhere" in capsys.readouterr().out
    # The per-cycle retry stays (it recovers when the orphan exits), but the
    # operator is paged once instead of never.
    assert len(alerts) == 1 and alerts[0][0] == "error"


def test_sidecar_shutdown_stays_inside_the_launch_agent_exit_timeout() -> None:
    import manage_launch_agent

    grace = supervisor._sidecar_grace_seconds(10.0)
    worst_case_shutdown = 10.0 + grace + grace

    assert grace == supervisor.SIDECAR_TERMINATE_GRACE_SECONDS
    assert supervisor._sidecar_grace_seconds(1.0) == 1.0
    assert worst_case_shutdown < manage_launch_agent.build_plist(
        # Route and accounts are deliberately required, so this spells them out.
        manage_launch_agent.LaunchAgentSpec(
            route="youtube_to_tiktok",
            accounts=("example_account",),
        )
    )["ExitTimeOut"]


@pytest.mark.asyncio
async def test_approval_worker_reports_no_pending_interrupt() -> None:
    class EmptyApp:
        async def aget_state(self, config: object) -> object:
            return SimpleNamespace(interrupts=())

    with pytest.raises(approval_worker.NoPendingApprovalError):
        await approval_worker._pending_interrupt_payload(EmptyApp(), {})


def test_stage_value_normalizes_enum_and_serialized_values() -> None:
    from models import PipelineStage

    assert approval_worker._stage_value(PipelineStage.PUBLISHED) == "published"
    assert approval_worker._stage_value("failed") == "failed"
    assert approval_worker._stage_value(None) == ""


def test_silent_scheduler_exit_pages_the_operator_with_its_code(
    tmp_path: Path,
) -> None:
    alerts: list[tuple[str, str]] = []

    result = supervisor.run_supervised_cycle(
        _config(tmp_path),
        run=lambda command, timeout, grace: 2,
        notify=lambda kind, message: alerts.append((kind, message)),
        thread_id="misconfigured-thread",
    )

    assert result == 2
    assert len(alerts) == 1
    assert alerts[0][0] == "error"
    assert "code 2" in alerts[0][1]


def test_scheduler_cycle_outcomes_are_not_paged_twice(tmp_path: Path) -> None:
    for exit_code in sorted(supervisor.SCHEDULER_SELF_REPORTED_EXITS):
        alerts: list[tuple[str, str]] = []

        result = supervisor.run_supervised_cycle(
            _config(tmp_path),
            run=lambda command, timeout, grace, code=exit_code: code,
            notify=lambda kind, message: alerts.append((kind, message)),
            thread_id="reported-thread",
        )

        assert result == exit_code
        assert alerts == []


def test_unhandled_supervisor_fault_alerts_backs_off_and_frees_sidecars(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager

    alerts: list[tuple[str, str]] = []
    backoffs: list[float] = []
    stopped: list[float] = []

    @contextmanager
    def fake_lock(_path: Path):
        yield

    class Sidecar:
        def stop(self, terminate_grace_seconds: float) -> None:
            stopped.append(terminate_grace_seconds)

    def exploding_cycle(_config: object, **_kwargs: object) -> int:
        raise ZeroDivisionError("boom")

    monkeypatch.setattr(supervisor.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(supervisor, "single_instance_lock", fake_lock)
    monkeypatch.setattr(
        supervisor,
        "default_notifier",
        lambda _settings: lambda kind, message: alerts.append((kind, message)),
    )
    monkeypatch.setattr(supervisor, "run_supervised_cycle", exploding_cycle)
    monkeypatch.setattr(supervisor, "should_start_feedback_worker", lambda _c: True)
    monkeypatch.setattr(supervisor, "start_feedback_worker", lambda _log: Sidecar())
    monkeypatch.setattr(
        supervisor,
        "_backoff_after_unhandled_error",
        lambda: backoffs.append(supervisor.UNHANDLED_ERROR_BACKOFF_SECONDS),
    )

    result = supervisor.main(["--", "--accounts", "example_creator_b"])

    assert result == supervisor.EXIT_SUPERVISOR_ERROR
    assert len(alerts) == 1 and alerts[0][0] == "error"
    # Stopped exactly once, before the backoff, so nothing outlives this process.
    assert stopped == [supervisor.SIDECAR_TERMINATE_GRACE_SECONDS]
    assert backoffs == [supervisor.UNHANDLED_ERROR_BACKOFF_SECONDS]


def test_backoff_treats_a_launch_agent_stop_as_a_clean_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def interrupted(_seconds: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(supervisor.time, "sleep", interrupted)

    supervisor._backoff_after_unhandled_error(0.0)


def test_a_missing_caffeinate_does_not_stop_the_supervisor(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A weaker power guarantee is not a reason to stop orchestrating."""

    monkeypatch.setattr(supervisor, "CAFFEINATE_BIN", tmp_path / "absent")

    assert supervisor.hold_sleep_assertion() is None


def test_the_sleep_assertion_is_tied_to_this_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An assertion that outlived the supervisor would pin the Mac awake."""

    launched: dict[str, object] = {}

    class _FakePopen:
        def poll(self) -> int | None:
            return None

        def terminate(self) -> None:
            launched["terminated"] = True

    def _fake_popen(command, **kwargs):
        launched["command"] = list(command)
        return _FakePopen()

    monkeypatch.setattr(supervisor, "CAFFEINATE_BIN", Path(sys.executable))
    monkeypatch.setattr(supervisor.subprocess, "Popen", _fake_popen)

    process = supervisor.hold_sleep_assertion()
    command = launched["command"]

    assert command[1:4] == ["-i", "-m", "-w"]
    assert command[4] == str(os.getpid())

    supervisor._release_sleep_assertion(process)
    assert launched.get("terminated") is True


def test_a_heartbeat_failure_never_stops_a_cycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple[str, str]] = []

    class _Broken:
        def observe_cycle(self):
            raise RuntimeError("state is unreadable")

    supervisor._report_heartbeat(
        _Broken(), notify=lambda level, message: sent.append((level, message))
    )

    assert sent == []


def test_the_gap_after_an_outage_is_reported_to_the_operator(
    tmp_path: Path,
) -> None:
    """A silent 39-hour sleep has to arrive as a message once cycling resumes."""

    from datetime import datetime, timedelta, timezone

    from services.uptime_heartbeat import SupervisorHeartbeat

    sent: list[tuple[str, str]] = []
    heartbeat = SupervisorHeartbeat(tmp_path, interval_seconds=900.0)
    start = datetime(2026, 8, 9, 20, 0, tzinfo=timezone.utc)
    heartbeat.observe_cycle(now=start)

    class _Resumed:
        def observe_cycle(self):
            return heartbeat.observe_cycle(now=start + timedelta(hours=39))

    supervisor._report_heartbeat(
        _Resumed(), notify=lambda level, message: sent.append((level, message))
    )

    assert len(sent) == 1
    level, message = sent[0]
    assert level == "error"
    assert "39.0 hours" in message


def test_the_planned_wait_is_recorded_and_never_stops_a_cycle(
    tmp_path: Path,
) -> None:
    import json

    from services.uptime_heartbeat import SupervisorHeartbeat

    heartbeat = SupervisorHeartbeat(tmp_path, interval_seconds=900.0)
    supervisor._expect_next_cycle(heartbeat, 3600.0)
    state = json.loads(heartbeat.path.read_text(encoding="utf-8"))
    assert "next_cycle_due_at" in state

    class _Broken:
        def expect_next_cycle(self, delay_seconds: float) -> None:
            raise RuntimeError("state is unwritable")

    supervisor._expect_next_cycle(_Broken(), 900.0)  # type: ignore[arg-type]


def test_a_broken_uptime_monitor_never_stops_a_cycle() -> None:
    class _Broken:
        def beat(self) -> None:
            raise RuntimeError("the monitor is unreachable in a novel way")

    supervisor._beat_uptime(_Broken())


def test_every_loop_iteration_reports_life_to_the_external_monitor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Telegram heartbeat cannot report a Mac stuck at the unlock screen.

    Only a beat sent outward while things are fine lets a third party notice
    the silence that follows.
    """

    from contextlib import contextmanager

    beats: list[str] = []

    class _Recorder:
        def __init__(self, base_url: object, slug: str, **_kwargs: object) -> None:
            self.slug = slug

        def start(self) -> None:
            beats.append(f"{self.slug}:start")

        def beat(self) -> None:
            beats.append(f"{self.slug}:success")

        def fail(self) -> None:
            beats.append(f"{self.slug}:fail")

    @contextmanager
    def fake_lock(_path: Path):
        yield

    monkeypatch.setattr(supervisor.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(supervisor, "single_instance_lock", fake_lock)
    monkeypatch.setattr(supervisor, "default_notifier", lambda _s: lambda *_a: None)
    monkeypatch.setattr(supervisor, "run_supervised_cycle", lambda *_a, **_k: 0)
    monkeypatch.setattr(supervisor, "UptimePing", _Recorder)

    supervisor.main(
        ["--once", "--ping-slug", "youtube-to-tiktok", "--", "--accounts", "example_creator_b"]
    )

    assert beats == ["youtube-to-tiktok:start", "youtube-to-tiktok:success"]


def test_dry_run_never_contacts_the_external_uptime_monitor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Zero-cost verification must not create a false monitor event."""

    from contextlib import contextmanager

    configured_urls: list[object] = []

    class _Recorder:
        def __init__(self, base_url: object, _slug: str, **_kwargs: object) -> None:
            configured_urls.append(base_url)

        def start(self) -> None:
            return None

        def beat(self) -> None:
            return None

    @contextmanager
    def fake_lock(_path: Path):
        yield

    monkeypatch.setattr(supervisor.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(supervisor, "single_instance_lock", fake_lock)
    monkeypatch.setattr(supervisor, "default_notifier", lambda _s: lambda *_a: None)
    monkeypatch.setattr(supervisor, "UptimePing", _Recorder)

    assert supervisor.main(["--dry-run", "--", "--accounts", "example_creator_b"]) == 0
    assert configured_urls == [None]


def test_route_failure_is_reported_to_the_existing_uptime_monitor() -> None:
    outcomes: list[str] = []

    class _Recorder:
        def beat(self) -> None:
            outcomes.append("success")

        def fail(self) -> None:
            outcomes.append("fail")

    supervisor._complete_uptime(_Recorder(), route_ready=False)

    assert outcomes == ["fail"]


def test_the_approval_window_covers_every_revision_round() -> None:
    """One decision's worth of patience is not enough once revisions exist.

    The supervisor gives each cycle a fresh thread id, so a window that expires
    mid-revision strands that thread: no later cycle ever looks at it again.
    """

    settings = Settings(
        mock_mode=True,
        telegram_approval_timeout_seconds=600,
        telegram_poll_timeout_seconds=30,
        request_timeout_seconds=30,
        _env_file=None,
    )

    single = supervisor._minimum_approval_timeout(settings, revision_max_rounds=0)
    looped = supervisor._minimum_approval_timeout(settings, revision_max_rounds=2)

    assert looped > single * 2
    # A render is the slow part of a round and the pipeline already allows
    # itself half an hour for one, so two rounds add at least an hour.
    assert looped - single * 3 >= 3600


def test_competitor_capture_runs_and_never_blocks_the_cycle(tmp_path: Path) -> None:
    """Niche research is context, not a gate: its failure must not stop publishing."""

    calls: list[tuple[str, ...]] = []
    alerts: list[tuple[str, str]] = []

    def run(command: object, timeout: float, grace: float) -> int:
        call = tuple(command)
        calls.append(call)
        return 1 if call[1] == str(supervisor.COMPETITOR_WORKER_SCRIPT) else 0

    config = _config(
        tmp_path,
        competitor_capture_enabled=True,
        competitor_max_age_hours=24.0,
    )

    result = supervisor.run_supervised_cycle(
        config,
        run=run,
        notify=lambda kind, message: alerts.append((kind, message)),
        thread_id="competitor-thread",
    )

    scripts = [call[1] for call in calls]
    assert result == 0
    assert str(supervisor.COMPETITOR_WORKER_SCRIPT) in scripts
    assert str(supervisor.SCHEDULER_SCRIPT) in scripts
    assert alerts == []


def test_the_scheduled_capture_carries_its_freshness_guard(tmp_path: Path) -> None:
    """Without the guard it would refetch every channel every fifteen minutes."""

    commands = supervisor.build_cycle_commands(
        _config(
            tmp_path,
            competitor_capture_enabled=True,
            competitor_max_age_hours=24.0,
        ),
        thread_id="competitor-thread",
    )

    assert commands.competitor is not None
    assert "--max-age-hours" in commands.competitor
    assert "24.0" in commands.competitor


def test_competitor_capture_is_off_unless_it_is_turned_on(tmp_path: Path) -> None:
    commands = supervisor.build_cycle_commands(
        _config(tmp_path), thread_id="competitor-thread"
    )

    assert commands.competitor is None
