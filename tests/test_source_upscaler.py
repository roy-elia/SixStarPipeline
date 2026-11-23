"""Tests for the Real-ESRGAN source rescue service."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from config import Settings
from services.source_upscaler import (
    SourceUpscaleError,
    SourceUpscaleService,
    UpscaleOutcome,
)


def _settings(tmp_path: Path, **overrides) -> Settings:
    model = tmp_path / "realesr-general-x4v3.pth"
    model.write_bytes(b"not a real checkpoint")
    base = dict(
        mock_mode=True,
        source_upscale_rescue_enabled=True,
        source_upscale_model_path=model,
        _env_file=None,
    )
    base.update(overrides)
    return Settings(**base)


class _FakeProcess:
    def __init__(self, returncode: int = 0) -> None:
        self.returncode = returncode


def _stub_run(monkeypatch, stdout: bytes, *, returncode: int = 0) -> list[list[str]]:
    """Capture the spawned command and feed back a canned worker result."""

    commands: list[list[str]] = []

    async def fake_spawn(command, *_args, **_kwargs):
        commands.append(command)
        return _FakeProcess(returncode)

    async def fake_communicate(_process, **_kwargs):
        return stdout, b""

    monkeypatch.setattr("services.source_upscaler.spawn_process", fake_spawn)
    monkeypatch.setattr(
        "services.source_upscaler.communicate_with_cleanup", fake_communicate
    )
    return commands


def test_default_interpreter_is_a_spec_the_spawner_will_accept() -> None:
    # resolve_executable rejects relative paths, so a repo-relative default
    # would fail only at the moment someone first enables the rescue.
    from services.subprocess_security import resolve_executable

    resolve_executable(Settings(mock_mode=True, _env_file=None).source_upscale_python_bin)


def test_should_rescue_only_below_the_target_width(tmp_path: Path) -> None:
    service = SourceUpscaleService(settings=_settings(tmp_path))

    assert service.should_rescue(720) is True
    # A source already at the canvas width is never enlarged by the fit, so
    # paying ten minutes of GPU for it would buy nothing.
    assert service.should_rescue(1080) is False
    assert service.should_rescue(1440) is False


def test_should_rescue_is_off_unless_explicitly_enabled(tmp_path: Path) -> None:
    service = SourceUpscaleService(
        settings=_settings(tmp_path, source_upscale_rescue_enabled=False)
    )

    assert service.should_rescue(720) is False


@pytest.mark.asyncio
async def test_rescue_reports_worker_geometry_and_passes_target_width(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "source.upscaled.mp4"
    destination.write_bytes(b"rendered")
    result = json.dumps(
        {
            "status": "success",
            "outputPath": str(destination),
            "frames": 900,
            "width": 1080,
            "height": 1350,
            "device": "mps",
            "fp16": True,
            "elapsedSeconds": 640.2,
        }
    ).encode()
    commands = _stub_run(monkeypatch, result)
    service = SourceUpscaleService(settings=_settings(tmp_path))

    outcome = await service.rescue(tmp_path / "source.mp4", destination)

    assert outcome == UpscaleOutcome(
        applied=True,
        output_path=destination,
        width=1080,
        height=1350,
        frames=900,
        elapsed_seconds=640.2,
        device="mps",
    )
    assert "--target-width" in commands[0]
    assert commands[0][commands[0].index("--target-width") + 1] == "1080"
    assert "--fp16" in commands[0]


@pytest.mark.asyncio
async def test_rescue_is_a_no_op_when_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands = _stub_run(monkeypatch, b"")
    service = SourceUpscaleService(
        settings=_settings(tmp_path, source_upscale_rescue_enabled=False)
    )

    outcome = await service.rescue(tmp_path / "in.mp4", tmp_path / "out.mp4")

    assert outcome.applied is False
    assert outcome.skipped_reason == "rescue is disabled"
    assert commands == [], "a disabled rescue must not spawn the worker"


@pytest.mark.asyncio
async def test_rescue_names_the_missing_model_rather_than_failing_obscurely(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path, source_upscale_model_path=tmp_path / "absent.pth")
    service = SourceUpscaleService(settings=settings)

    with pytest.raises(SourceUpscaleError, match="upscale model is missing"):
        await service.rescue(tmp_path / "in.mp4", tmp_path / "out.mp4")


@pytest.mark.asyncio
async def test_rescue_raises_when_the_worker_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_run(monkeypatch, b"", returncode=1)
    service = SourceUpscaleService(settings=_settings(tmp_path))

    with pytest.raises(SourceUpscaleError, match="worker failed"):
        await service.rescue(tmp_path / "in.mp4", tmp_path / "out.mp4")


@pytest.mark.asyncio
async def test_rescue_rejects_a_success_claim_with_no_output_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Trusting the worker's own status would hand the renderer a missing file.
    result = json.dumps({"status": "success", "width": 1080}).encode()
    _stub_run(monkeypatch, result)
    service = SourceUpscaleService(settings=_settings(tmp_path))

    with pytest.raises(SourceUpscaleError, match="no output file"):
        await service.rescue(tmp_path / "in.mp4", tmp_path / "missing.mp4")


@pytest.mark.asyncio
async def test_rescue_surfaces_a_worker_error_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = json.dumps({"status": "error", "message": "decoded no frames"}).encode()
    _stub_run(monkeypatch, result)
    service = SourceUpscaleService(settings=_settings(tmp_path))

    with pytest.raises(SourceUpscaleError, match="decoded no frames"):
        await service.rescue(tmp_path / "in.mp4", tmp_path / "out.mp4")


@pytest.mark.asyncio
async def test_rescue_rejects_unparseable_worker_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_run(monkeypatch, b"traceback, not json\n")
    service = SourceUpscaleService(settings=_settings(tmp_path))

    with pytest.raises(SourceUpscaleError, match="invalid JSON"):
        await service.rescue(tmp_path / "in.mp4", tmp_path / "out.mp4")


@pytest.mark.asyncio
async def test_a_completed_rescue_is_reused_instead_of_spent_again(
    tmp_path: Path, monkeypatch
) -> None:
    """Twelve minutes of GPU time is not worth paying twice for one file.

    The render retry calls render_video again on failure, and the destination
    is a stable per-thread path, so without this the second attempt redoes the
    whole pass on a box whose contention caused the first failure.
    """

    settings = _settings(tmp_path)
    service = SourceUpscaleService(settings=settings)
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source bytes")
    destination = tmp_path / "source.upscaled.mp4"
    # Stands in for the bytes the worker writes; the stub cannot.
    destination.write_bytes(b"rendered")

    payload = {
        "status": "success",
        "width": 1080,
        "height": 1350,
        "frames": 900,
        "elapsedSeconds": 712.4,
        "device": "mps",
    }
    commands = _stub_run(monkeypatch, json.dumps(payload).encode("utf-8"))

    first = await service.rescue(source, destination)
    assert first.applied is True
    assert len(commands) == 1

    second = await service.rescue(source, destination)

    assert len(commands) == 1, "the worker was spawned a second time"
    assert second.applied is True
    assert second.output_path == destination
    # The disclosure shown at approval quotes these, so a reuse cannot lose them.
    assert (second.width, second.height, second.frames) == (1080, 1350, 900)


@pytest.mark.asyncio
async def test_an_incomplete_rescue_is_not_mistaken_for_a_finished_one(
    tmp_path: Path, monkeypatch
) -> None:
    """A killed upscale leaves bytes behind; only a receipt proves completion."""

    settings = _settings(tmp_path)
    service = SourceUpscaleService(settings=settings)
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source bytes")
    destination = tmp_path / "source.upscaled.mp4"
    destination.write_bytes(b"half a video, the worker died here")

    payload = {"status": "success", "width": 1080, "height": 1350, "frames": 900}
    commands = _stub_run(monkeypatch, json.dumps(payload).encode("utf-8"))

    outcome = await service.rescue(source, destination)

    assert len(commands) == 1, "a partial file was reused as if it were finished"
    assert outcome.applied is True
