from __future__ import annotations

import json
from types import SimpleNamespace
from pathlib import Path

import pytest

import services.remotion_runtime as runtime_module
from services.remotion_runtime import (
    RemotionRuntimeError,
    RemotionRuntimeReport,
    inspect_remotion_runtime,
    synchronize_remotion_runtime,
)


def _runtime(tmp_path: Path, *, install_media: bool = True) -> Path:
    project = tmp_path / "watermark"
    (project / "scripts").mkdir(parents=True)
    (project / "src").mkdir()
    (project / "scripts" / "renderEdit.mjs").write_text("export {};\n")
    (project / "src" / "index.ts").write_text("export {};\n")
    dependencies = {"@remotion/media": "4.0.486", "remotion": "4.0.486"}
    (project / "package.json").write_text(
        json.dumps({"dependencies": dependencies}), encoding="utf-8"
    )
    (project / "package-lock.json").write_text(
        json.dumps(
            {
                "lockfileVersion": 3,
                "packages": {
                    "": {"dependencies": dependencies},
                    "node_modules/@remotion/media": {"version": "4.0.486"},
                    "node_modules/remotion": {"version": "4.0.486"},
                },
            }
        ),
        encoding="utf-8",
    )
    for dependency in dependencies:
        if dependency == "@remotion/media" and not install_media:
            continue
        manifest = project / "node_modules" / dependency / "package.json"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(json.dumps({"version": "4.0.486"}), encoding="utf-8")
    return project


def test_runtime_check_catches_declared_but_missing_dependency(tmp_path: Path) -> None:
    report = inspect_remotion_runtime(_runtime(tmp_path, install_media=False))

    assert report.ready is False
    assert report.installed_dependencies == 1
    assert "installed dependency is missing or invalid: @remotion/media" in report.issues
    with pytest.raises(RemotionRuntimeError):
        report.require_ready()


def test_runtime_check_binds_installed_versions_to_lock(tmp_path: Path) -> None:
    report = inspect_remotion_runtime(_runtime(tmp_path))

    assert report.ready is True
    assert report.declared_dependencies == 2
    assert report.installed_dependencies == 2
    assert report.package_lock_sha256 is not None


def test_runtime_sync_refuses_while_render_lock_is_held(tmp_path: Path) -> None:
    import fcntl
    import os

    project = _runtime(tmp_path)
    render_lock = tmp_path / "render.lock"
    fd = os.open(render_lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(RemotionRuntimeError, match="render is active"):
            synchronize_remotion_runtime(project, render_lock_path=render_lock)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_runtime_sync_restores_previous_tree_when_final_validation_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = _runtime(tmp_path)
    marker = project / "node_modules" / "old-runtime-marker"
    marker.write_text("preserve me", encoding="utf-8")

    def fake_npm(_command: list[str], **kwargs: object) -> SimpleNamespace:
        staging = Path(str(kwargs["cwd"]))
        dependencies = json.loads(
            (staging / "package.json").read_text(encoding="utf-8")
        )["dependencies"]
        for name, version in dependencies.items():
            manifest = staging / "node_modules" / name / "package.json"
            manifest.parent.mkdir(parents=True, exist_ok=True)
            manifest.write_text(json.dumps({"version": version}), encoding="utf-8")
        return SimpleNamespace(returncode=0, stderr="", stdout="")

    real_inspect = runtime_module.inspect_remotion_runtime

    def fail_final_validation(path: Path) -> RemotionRuntimeReport:
        if path.resolve() == project.resolve():
            return RemotionRuntimeReport(False, None, 2, 1, ("forced failure",))
        return real_inspect(path)

    monkeypatch.setattr(runtime_module.subprocess, "run", fake_npm)
    monkeypatch.setattr(
        runtime_module,
        "inspect_remotion_runtime",
        fail_final_validation,
    )

    with pytest.raises(RemotionRuntimeError, match="forced failure"):
        synchronize_remotion_runtime(
            project,
            render_lock_path=tmp_path / "render.lock",
        )

    assert marker.read_text(encoding="utf-8") == "preserve me"
    assert not (project / ".node_modules.previous").exists()
