"""Security and lifecycle tests for local media subprocesses."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from services import subprocess_security
from services.subprocess_security import (
    communicate_with_cleanup,
    minimal_subprocess_environment,
    resolve_executable,
    spawn_process,
    terminate_process_tree,
)


def test_minimal_environments_exclude_secrets_and_injection_hooks(tmp_path) -> None:
    source = {
        "HOME": str(tmp_path),
        "PATH": os.defpath,
        "LANG": "C.UTF-8",
        "TMPDIR": str(tmp_path),
        "FONTCONFIG_PATH": "/etc/fonts",
        "NODE_ENV": "production",
        "NODE_PATH": "/opt/remotion/node_modules",
        "NODE_OPTIONS": "--require=/tmp/injected.js",
        "PYTHONPATH": "/tmp/injected",
        "OPENAI_API_KEY": "openai-secret",
        "APIFY_API_TOKEN": "apify-secret",
        "AWS_SECRET_ACCESS_KEY": "aws-secret",
        "GITHUB_TOKEN": "github-secret",
    }

    media_environment = minimal_subprocess_environment("media", source)
    node_environment = minimal_subprocess_environment("node", source)

    assert set(media_environment) == {
        "HOME",
        "PATH",
        "LANG",
        "TMPDIR",
        "FONTCONFIG_PATH",
    }
    assert media_environment["HOME"] == str(tmp_path)
    assert media_environment["LANG"] == "C.UTF-8"
    assert media_environment["TMPDIR"] == str(tmp_path)
    assert media_environment["FONTCONFIG_PATH"] == "/etc/fonts"
    assert all(Path(entry).is_absolute() for entry in media_environment["PATH"].split(os.pathsep))
    assert node_environment == {
        **media_environment,
        "NODE_ENV": "production",
        "NODE_PATH": "/opt/remotion/node_modules",
    }
    assert not any("secret" in value for value in node_environment.values())


def test_resolve_executable_returns_canonical_absolute_path() -> None:
    resolved = Path(resolve_executable(sys.executable))

    assert resolved.is_absolute()
    assert resolved == Path(sys.executable).resolve()
    assert os.access(resolved, os.X_OK)


@pytest.mark.asyncio
async def test_launcher_excludes_parent_secret_and_preserves_process_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-cross-exec")
    script = (
        "import json, os; "
        "print(json.dumps({'secret': os.getenv('OPENAI_API_KEY'), "
        "'process_group': os.getpgrp()}))"
    )

    process = await spawn_process([sys.executable, "-c", script], runtime="python")
    stdout, _stderr = await communicate_with_cleanup(
        process,
        timeout_seconds=5,
        timeout_message="environment probe timed out",
    )
    result = json.loads(stdout)

    assert result == {"secret": None, "process_group": os.getpgrp()}


@pytest.mark.asyncio
async def test_python_runtime_preserves_current_virtualenv() -> None:
    script = "import json, sys; print(json.dumps({'prefix': sys.prefix}))"

    process = await spawn_process([sys.executable, "-c", script], runtime="python")
    stdout, _stderr = await communicate_with_cleanup(
        process,
        timeout_seconds=5,
        timeout_message="virtualenv probe timed out",
    )

    assert json.loads(stdout) == {"prefix": sys.prefix}


@pytest.mark.asyncio
async def test_python_runtime_preserves_configured_virtualenv_path(
    tmp_path: Path,
) -> None:
    configured_python = tmp_path / "python"
    configured_python.symlink_to(sys.executable)

    process = await spawn_process(
        [str(configured_python), "-c", "import sys; print(sys.executable)"],
        runtime="python",
    )
    stdout, _stderr = await communicate_with_cleanup(
        process,
        timeout_seconds=5,
        timeout_message="configured Python probe timed out",
    )

    assert Path(stdout.decode().strip()) == configured_python


@pytest.mark.asyncio
async def test_cancellation_terminates_and_reaps_child_tree(tmp_path) -> None:
    grandchild_pid_path = tmp_path / "grandchild.pid"
    child_script = (
        "import pathlib, subprocess, sys, time; "
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"pathlib.Path({str(grandchild_pid_path)!r}).write_text(str(child.pid)); "
        "time.sleep(60)"
    )
    process = await spawn_process([sys.executable, "-c", child_script], runtime="python")
    communication = asyncio.create_task(
        communicate_with_cleanup(
            process,
            timeout_seconds=60,
            timeout_message="test process timed out",
        )
    )
    await _wait_for_file(grandchild_pid_path)
    grandchild_pid = int(grandchild_pid_path.read_text())

    communication.cancel()
    with pytest.raises(asyncio.CancelledError):
        await communication

    assert process.returncode is not None
    await _wait_until_not_running(grandchild_pid)


@pytest.mark.asyncio
async def test_timeout_terminates_and_reaps_direct_child() -> None:
    process = await spawn_process(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        runtime="python",
    )

    with pytest.raises(TimeoutError, match="focused timeout"):
        await communicate_with_cleanup(
            process,
            timeout_seconds=0.01,
            timeout_message="focused timeout",
        )

    assert process.returncode is not None


@pytest.mark.asyncio
async def test_cleanup_freezes_child_and_rekills_the_first_sweep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    signalled: list[tuple[tuple[int, ...], object]] = []
    sweeps: list[list[int]] = [[77], []]

    class ExitingProcess:
        pid = 4242
        returncode: int | None = None

        def terminate(self) -> None:
            self.returncode = -signal.SIGTERM

        def kill(self) -> None:
            pytest.fail("a terminated child must not need SIGKILL")

        async def wait(self) -> int:
            return self.returncode or 0

    def fake_descendants(root_pid: int) -> list[int]:
        assert root_pid == ExitingProcess.pid
        return sweeps.pop(0)

    monkeypatch.setattr(subprocess_security, "_descendant_pids", fake_descendants)
    monkeypatch.setattr(
        subprocess_security,
        "_signal_pids",
        lambda pids, requested_signal: signalled.append(
            (tuple(pids), requested_signal)
        ),
    )

    await terminate_process_tree(ExitingProcess(), grace_seconds=0.01)

    # The child is frozen across the enumerate-and-kill sweep so it cannot fork a
    # grandchild the post-exit walk would no longer see.
    assert signalled[0] == ((4242,), signal.SIGSTOP)
    assert signalled[1] == ((77,), signal.SIGKILL)
    assert signalled[2] == ((4242,), signal.SIGCONT)
    # The second walk is rooted at the exited child and finds nothing, so the
    # first sweep's descendants must be re-signalled explicitly.
    assert signalled[-1] == ((77,), signal.SIGKILL)
    assert not sweeps


async def _wait_for_file(path: Path) -> None:
    for _ in range(100):
        if path.exists():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("child did not report its descendant PID")


async def _wait_until_not_running(pid: int) -> None:
    for _ in range(100):
        result = subprocess.run(
            ["/bin/ps", "-o", "stat=", "-p", str(pid)],
            check=False,
            capture_output=True,
            env={"PATH": os.defpath, "LC_ALL": "C"},
            shell=False,
            text=True,
        )
        if not result.stdout.strip() or result.stdout.lstrip().startswith("Z"):
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"descendant process {pid} is still running")
