"""Rescue narrow sources with Real-ESRGAN before they reach the renderer.

The vertical composition contain-fits into 1080x1920, so a source narrower than
1080 gets enlarged to fill the frame, which is how a 356 kbps 720x900 clip
reached YouTube looking like one. ``source_max_upscale_factor`` rejects those
outright; this service is the alternative, lifting the source to the canvas
width so the fit downscales instead.

It is deliberately expensive and deliberately off by default. Measured 1.4 fps
at fp16 on MPS, roughly 10-12 minutes of sustained GPU per 30s source, on the
same machine that already loses about one render in four to contention. It runs
once per render, on the winning candidate only, never during scouting.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from config import Settings
from services.subprocess_security import (
    communicate_with_cleanup,
    resolve_executable,
    spawn_process,
)

#: Standalone worker, run under the isolated torch interpreter.
_WORKER_SCRIPT = Path(__file__).resolve().parent.parent / "upscale_source.py"


class SourceUpscaleError(RuntimeError):
    """A rescue attempt failed; the caller decides whether that is fatal."""


@dataclass(frozen=True)
class UpscaleOutcome:
    """Result of one rescue attempt."""

    applied: bool
    output_path: Path | None = None
    width: int | None = None
    height: int | None = None
    frames: int | None = None
    elapsed_seconds: float | None = None
    device: str | None = None
    skipped_reason: str | None = None


class SourceUpscaleService:
    """Lift a narrow source to the vertical canvas width."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def should_rescue(self, width: int) -> bool:
        """Return whether a source of this width is worth the GPU time."""

        return (
            self.settings.source_upscale_rescue_enabled
            and width < self.settings.source_upscale_target_width
        )

    async def rescue(self, source: Path, destination: Path) -> UpscaleOutcome:
        """Upscale ``source`` into ``destination``, or explain why it was skipped."""

        if not self.settings.source_upscale_rescue_enabled:
            return UpscaleOutcome(applied=False, skipped_reason="rescue is disabled")

        # A finished rescue is worth ~12 minutes of GPU time and the destination
        # is a stable per-thread path, so a second render attempt on the same
        # candidate would otherwise redo the whole pass - on a box whose
        # contention is what failed the first attempt. Checked before the model
        # is required: reusing a completed output does not need the checkpoint.
        #
        # Keyed on the destination rather than on a digest of the input, which
        # holds because the only caller writes it inside one thread's work
        # directory and the chain feeding it - download, transcode, inpaint - is
        # deterministic for a given source. Move this to a content key if a
        # caller ever points two different sources at one destination.
        reused = self._completed_rescue(destination)
        if reused is not None:
            return reused

        model_path = Path(self.settings.source_upscale_model_path)
        if not model_path.is_file():
            raise SourceUpscaleError(
                f"the upscale model is missing at {model_path}; fetch "
                "realesr-general-x4v3.pth from the Real-ESRGAN releases"
            )

        command = [
            self.settings.source_upscale_python_bin,
            str(_WORKER_SCRIPT),
            "--input", str(source),
            "--output", str(destination),
            "--model", str(model_path),
            "--target-width", str(self.settings.source_upscale_target_width),
            "--ffmpeg", resolve_executable(self.settings.ffmpeg_bin),
            "--ffprobe", resolve_executable(self.settings.ffprobe_bin),
            "--device", self.settings.source_upscale_device,
        ]
        if self.settings.source_upscale_fp16:
            command.append("--fp16")

        process = await spawn_process(command, runtime="python")
        stdout, stderr = await communicate_with_cleanup(
            process,
            timeout_seconds=self.settings.source_upscale_timeout_seconds,
            timeout_message="source upscale timed out",
        )
        if process.returncode != 0:
            raise SourceUpscaleError(
                "the source upscale worker failed: "
                + stderr.decode("utf-8", errors="replace").strip()[-500:]
            )

        payload = self._parse_result(stdout)
        if payload.get("status") != "success":
            raise SourceUpscaleError(
                f"the source upscale worker reported: {payload.get('message')}"
            )
        if not destination.is_file():
            raise SourceUpscaleError("the source upscale produced no output file")

        # Written only after the output is confirmed present, so the receipt's
        # existence is what distinguishes a finished rescue from the bytes a
        # killed worker left behind. Nothing else can: a partial MP4 is still a
        # file of plausible size.
        self._write_receipt(destination, payload)

        return UpscaleOutcome(
            applied=True,
            output_path=destination,
            width=payload.get("width"),
            height=payload.get("height"),
            frames=payload.get("frames"),
            elapsed_seconds=payload.get("elapsedSeconds"),
            device=payload.get("device"),
        )

    @staticmethod
    def _receipt_path(destination: Path) -> Path:
        return destination.with_name(destination.name + ".json")

    def _write_receipt(self, destination: Path, payload: dict) -> None:
        """Record what the finished rescue produced, beside its output."""

        try:
            receipt = self._receipt_path(destination)
            receipt.write_text(json.dumps(payload), encoding="utf-8")
            receipt.chmod(0o600)
        except OSError:
            # A missing receipt only costs a redundant rescue later; failing the
            # render over one would cost the candidate.
            pass

    def _completed_rescue(self, destination: Path) -> UpscaleOutcome | None:
        """The outcome of an earlier finished rescue, if one is on disk.

        The geometry is read back rather than re-probed because the approval
        disclosure quotes it, and a reuse that reported nothing would silently
        turn a specific note into a vague one.
        """

        receipt = self._receipt_path(destination)
        if not destination.is_file() or not receipt.is_file():
            return None
        try:
            payload = json.loads(receipt.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(payload, dict) or payload.get("status") != "success":
            return None
        if destination.stat().st_size <= 0:
            return None
        return UpscaleOutcome(
            applied=True,
            output_path=destination,
            width=payload.get("width"),
            height=payload.get("height"),
            frames=payload.get("frames"),
            elapsed_seconds=payload.get("elapsedSeconds"),
            device=payload.get("device"),
        )

    @staticmethod
    def _parse_result(stdout: bytes) -> dict:
        """Read the worker's single JSON result line."""

        lines = [
            line.strip()
            for line in stdout.decode("utf-8", errors="replace").splitlines()
            if line.strip()
        ]
        if not lines:
            raise SourceUpscaleError("the source upscale worker returned no result")
        try:
            payload = json.loads(lines[-1])
        except json.JSONDecodeError as error:
            raise SourceUpscaleError(
                "the source upscale worker returned invalid JSON"
            ) from error
        if not isinstance(payload, dict):
            raise SourceUpscaleError("the source upscale worker returned invalid JSON")
        return payload
