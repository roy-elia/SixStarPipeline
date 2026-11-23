"""Hardened subprocess launching and lifecycle management for local media tools."""

from __future__ import annotations

import asyncio
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Literal, TypeVar


SubprocessRuntime = Literal["media", "node", "python"]
_ResultT = TypeVar("_ResultT")

_BASE_ENVIRONMENT_KEYS = frozenset(
    {
        "FONTCONFIG_FILE",
        "FONTCONFIG_PATH",
        "HOME",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "PATH",
        "TEMP",
        "TMP",
        "TMPDIR",
        "XDG_CACHE_HOME",
    }
)
_NODE_ENVIRONMENT_KEYS = frozenset({"NODE_ENV", "NODE_PATH"})
_PROCESS_LIST_PATHS = (Path("/bin/ps"), Path("/usr/bin/ps"))
_TERMINATE_GRACE_SECONDS = 1.0


def minimal_subprocess_environment(
    runtime: SubprocessRuntime = "media",
    source: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return an allowlisted environment containing no application credentials."""

    source = os.environ if source is None else source
    allowed = _BASE_ENVIRONMENT_KEYS
    if runtime == "node":
        allowed = allowed | _NODE_ENVIRONMENT_KEYS
    environment = {key: value for key, value in source.items() if key in allowed}
    environment["PATH"] = sanitized_path(source.get("PATH", os.defpath))
    return environment


def sanitized_path(value: str) -> str:
    """Return a deduplicated PATH of existing absolute directories only."""

    entries: list[str] = []
    for entry in value.split(os.pathsep):
        if not entry:
            continue
        candidate = Path(entry).expanduser()
        if not candidate.is_absolute() or not candidate.is_dir():
            continue
        resolved = str(candidate.resolve())
        if resolved not in entries:
            entries.append(resolved)
    return os.pathsep.join(entries) or os.defpath


def resolve_executable(executable: str) -> str:
    """Resolve a configured executable to an absolute, executable regular file."""

    configured = Path(executable).expanduser()
    if configured.parent != Path(".") and not configured.is_absolute():
        raise ValueError("configured executable paths must be absolute or a bare name")

    located = (
        str(configured)
        if configured.is_absolute()
        else shutil.which(executable, path=sanitized_path(os.environ.get("PATH", os.defpath)))
    )
    if located is None:
        raise FileNotFoundError(f"required executable not found: {executable}")
    try:
        resolved = Path(located).resolve(strict=True)
    except OSError as exc:
        raise FileNotFoundError(f"required executable not found: {executable}") from exc
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        raise PermissionError(f"configured executable is not executable: {executable}")
    return str(resolved)


async def spawn_process(
    command: Sequence[str],
    *,
    runtime: SubprocessRuntime = "media",
    cwd: str | Path | None = None,
) -> asyncio.subprocess.Process:
    """Launch a shell-free child that remains in its parent's process hierarchy."""

    if not command:
        raise ValueError("subprocess command cannot be empty")
    resolved_command = [
        _resolve_runtime_executable(command[0], runtime=runtime),
        *command[1:],
    ]
    creation = asyncio.create_task(
        asyncio.create_subprocess_exec(
            *resolved_command,
            cwd=str(cwd) if cwd is not None else None,
            env=minimal_subprocess_environment(runtime),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=False,
        )
    )
    try:
        return await asyncio.shield(creation)
    except asyncio.CancelledError:
        process = await _created_process_after_cancellation(creation)
        if process is not None:
            cleanup = asyncio.create_task(terminate_process_tree(process))
            await _await_uninterruptibly(cleanup)
        raise


async def communicate_with_cleanup(
    process: asyncio.subprocess.Process,
    *,
    timeout_seconds: float,
    timeout_message: str,
) -> tuple[bytes, bytes]:
    """Communicate with a child and always clean its tree on timeout/cancellation."""

    communication = asyncio.create_task(process.communicate())
    try:
        return await asyncio.wait_for(
            asyncio.shield(communication),
            timeout=timeout_seconds,
        )
    except asyncio.TimeoutError:
        await _cleanup_after_interruption(process, communication)
        raise TimeoutError(timeout_message) from None
    except asyncio.CancelledError:
        await _cleanup_after_interruption(process, communication)
        raise


async def terminate_process_tree(
    process: asyncio.subprocess.Process,
    *,
    grace_seconds: float = _TERMINATE_GRACE_SECONDS,
) -> None:
    """Terminate descendants and reap the direct child without using a new session."""

    # Freeze the direct child while its descendants are enumerated and killed. A
    # process that forks during that sweep would otherwise leave a grandchild
    # that is reparented to launchd the moment the child exits, and which the
    # post-exit sweep can no longer reach through the ppid table.
    if process.returncode is None:
        _signal_pids((process.pid,), signal.SIGSTOP)
    descendants = _descendant_pids(process.pid)
    _signal_pids(reversed(descendants), signal.SIGKILL)
    if process.returncode is None:
        _signal_pids((process.pid,), signal.SIGCONT)
        try:
            process.terminate()
        except ProcessLookupError:
            pass

    try:
        await asyncio.wait_for(asyncio.shield(process.wait()), timeout=grace_seconds)
    except asyncio.TimeoutError:
        pass

    # The second walk is rooted at the direct child, so it returns nothing once
    # that child has exited; re-signal the first sweep's pids as well.
    _signal_pids(reversed(_descendant_pids(process.pid)), signal.SIGKILL)
    _signal_pids(reversed(descendants), signal.SIGKILL)
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
    await process.wait()


async def _cleanup_after_interruption(
    process: asyncio.subprocess.Process,
    communication: asyncio.Task[tuple[bytes, bytes]],
) -> None:
    cleanup = asyncio.create_task(terminate_process_tree(process))
    await _await_uninterruptibly(cleanup)

    if not communication.done():
        try:
            await asyncio.wait_for(asyncio.shield(communication), timeout=1.0)
        except asyncio.TimeoutError:
            communication.cancel()
            try:
                await communication
            except asyncio.CancelledError:
                pass
    if communication.done() and not communication.cancelled():
        communication.exception()


async def _created_process_after_cancellation(
    creation: asyncio.Task[asyncio.subprocess.Process],
) -> asyncio.subprocess.Process | None:
    try:
        return await _await_uninterruptibly(creation)
    except Exception:
        return None


async def _await_uninterruptibly(task: asyncio.Task[_ResultT]) -> _ResultT:
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
    return await task


def _descendant_pids(root_pid: int) -> list[int]:
    ps_path = next((path for path in _PROCESS_LIST_PATHS if path.is_file()), None)
    if ps_path is None:
        return []
    try:
        result = subprocess.run(
            [str(ps_path), "-axo", "pid=,ppid="],
            check=True,
            capture_output=True,
            env={"PATH": os.defpath, "LC_ALL": "C"},
            shell=False,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return []

    children_by_parent: dict[int, list[int]] = {}
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) != 2:
            continue
        try:
            pid, parent_pid = (int(field) for field in fields)
        except ValueError:
            continue
        children_by_parent.setdefault(parent_pid, []).append(pid)

    descendants: list[int] = []
    pending = list(children_by_parent.get(root_pid, ()))
    while pending:
        pid = pending.pop()
        descendants.append(pid)
        pending.extend(children_by_parent.get(pid, ()))
    return descendants


def _signal_pids(pids: Iterable[int], requested_signal: signal.Signals) -> None:
    for pid in pids:
        try:
            os.kill(pid, requested_signal)
        except (ProcessLookupError, PermissionError):
            continue


def _resolve_runtime_executable(
    executable: str,
    *,
    runtime: SubprocessRuntime,
) -> str:
    """Preserve current virtualenv semantics after validating its interpreter."""

    configured = Path(executable).expanduser()
    configured_absolute = Path(os.path.abspath(os.fspath(configured)))
    current_python = Path(os.path.abspath(sys.executable))
    if runtime != "python" or not configured.is_absolute():
        return resolve_executable(executable)

    try:
        target = configured_absolute.resolve(strict=True)
    except OSError as exc:
        raise FileNotFoundError("configured Python interpreter is unavailable") from exc
    if not target.is_file() or not os.access(target, os.X_OK):
        raise PermissionError("configured Python interpreter is not executable")

    # Keep the configured path for Python launches. Python uses the path it was
    # invoked with to discover a neighboring pyvenv.cfg; resolving a venv
    # symlink here would silently switch the child to the system interpreter.
    return str(configured_absolute)
