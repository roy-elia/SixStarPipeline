"""Reproducible, lock-bound Remotion dependency verification and installation."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


REQUIRED_PROJECT_FILES = (
    "package.json",
    "package-lock.json",
    "scripts/renderEdit.mjs",
    "src/index.ts",
)


class RemotionRuntimeError(RuntimeError):
    """Raised when the locked renderer runtime is incomplete or unsafe."""


@dataclass(frozen=True, slots=True)
class RemotionRuntimeReport:
    ready: bool
    package_lock_sha256: str | None
    declared_dependencies: int
    installed_dependencies: int
    issues: tuple[str, ...]

    def as_dict(self) -> dict[str, object]:
        payload = asdict(self)
        payload["issues"] = list(self.issues)
        return payload

    def require_ready(self) -> None:
        if not self.ready:
            raise RemotionRuntimeError("; ".join(self.issues[:8]))


def inspect_remotion_runtime(project_dir: Path) -> RemotionRuntimeReport:
    """Compare the installed tree with package.json and its exact npm lock."""

    project = project_dir.expanduser().resolve()
    issues: list[str] = []
    for relative in REQUIRED_PROJECT_FILES:
        path = project / relative
        if path.is_symlink():
            issues.append(f"renderer file cannot be a symlink: {relative}")
        elif not path.is_file():
            issues.append(f"renderer file is missing: {relative}")
    package_path = project / "package.json"
    lock_path = project / "package-lock.json"
    if issues:
        return RemotionRuntimeReport(False, None, 0, 0, tuple(issues))
    try:
        package = _json_object(package_path)
        lock = _json_object(lock_path)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        return RemotionRuntimeReport(
            False,
            None,
            0,
            0,
            (f"renderer dependency metadata is invalid: {exc}",),
        )
    dependencies = package.get("dependencies")
    packages = lock.get("packages")
    if not isinstance(dependencies, dict) or not dependencies:
        issues.append("package.json has no runtime dependencies")
        dependencies = {}
    if not isinstance(packages, dict):
        issues.append("package-lock.json has no packages map")
        packages = {}
    lock_root = packages.get("")
    locked_dependencies = (
        lock_root.get("dependencies") if isinstance(lock_root, dict) else None
    )
    if locked_dependencies != dependencies:
        issues.append("package.json dependencies do not match package-lock.json")
    installed = 0
    for name, requested_version in sorted(dependencies.items()):
        if not isinstance(name, str) or not isinstance(requested_version, str):
            issues.append("package.json contains an invalid dependency entry")
            continue
        locked = packages.get(f"node_modules/{name}")
        locked_version = locked.get("version") if isinstance(locked, dict) else None
        if not isinstance(locked_version, str):
            issues.append(f"package-lock.json is missing {name}")
            continue
        installed_manifest = project / "node_modules" / name / "package.json"
        try:
            installed_payload = _json_object(installed_manifest)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            issues.append(f"installed dependency is missing or invalid: {name}")
            continue
        if installed_payload.get("version") != locked_version:
            issues.append(
                f"installed dependency version differs from lock: {name}"
            )
            continue
        installed += 1
    digest = hashlib.sha256(lock_path.read_bytes()).hexdigest()
    return RemotionRuntimeReport(
        ready=not issues,
        package_lock_sha256=digest,
        declared_dependencies=len(dependencies),
        installed_dependencies=installed,
        issues=tuple(issues),
    )


def synchronize_remotion_runtime(
    project_dir: Path,
    *,
    render_lock_path: Path,
    npm_bin: str = "npm",
    timeout_seconds: float = 900,
) -> RemotionRuntimeReport:
    """Stage ``npm ci`` and atomically replace node_modules while renders are idle."""

    project = project_dir.expanduser().resolve(strict=True)
    lock_path = render_lock_path.expanduser().resolve()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.parent.chmod(0o700)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    staging: Path | None = None
    backup = project / ".node_modules.previous"
    live = project / "node_modules"
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RemotionRuntimeError(
                "a render is active; dependency synchronization was not started"
            ) from None
        if backup.exists() or backup.is_symlink():
            raise RemotionRuntimeError(
                "a previous dependency rollback directory requires operator review"
            )
        if live.is_symlink():
            raise RemotionRuntimeError("renderer node_modules cannot be a symlink")
        staging = Path(tempfile.mkdtemp(prefix=".remotion-deps-", dir=project))
        for relative in REQUIRED_PROJECT_FILES:
            source = project / relative
            if source.is_symlink() or not source.is_file():
                raise RemotionRuntimeError(
                    f"renderer source metadata is missing or unsafe: {relative}"
                )
            destination = staging / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
        result = subprocess.run(
            [npm_bin, "ci", "--ignore-scripts", "--no-audit", "--no-fund"],
            cwd=staging,
            capture_output=True,
            text=True,
            shell=False,
            check=False,
            timeout=timeout_seconds,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "npm ci failed").strip()[-1500:]
            raise RemotionRuntimeError(detail)
        staged_report = inspect_remotion_runtime(staging)
        staged_report.require_ready()
        had_live_runtime = live.exists()
        if had_live_runtime:
            os.replace(live, backup)
        try:
            os.replace(staging / "node_modules", live)
            report = inspect_remotion_runtime(project)
            report.require_ready()
        except Exception:
            if live.exists():
                shutil.rmtree(live)
            if had_live_runtime and backup.exists():
                os.replace(backup, live)
            raise
        if had_live_runtime and backup.exists():
            shutil.rmtree(backup)
        return report
    except subprocess.TimeoutExpired:
        raise RemotionRuntimeError("npm ci exceeded its bounded timeout") from None
    finally:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _json_object(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"{path.name} must contain a JSON object")
    return payload


__all__ = [
    "RemotionRuntimeError",
    "RemotionRuntimeReport",
    "inspect_remotion_runtime",
    "synchronize_remotion_runtime",
]
