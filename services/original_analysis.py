"""Fail-closed manifest and staging for operator-owned analysis episodes."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator, model_validator

from models import StrictSchema
from services.subprocess_security import minimal_subprocess_environment, resolve_executable


_VOICE_SUFFIXES = frozenset({".aac", ".m4a", ".mp3", ".wav"})
_VISUAL_SUFFIXES = frozenset({".jpeg", ".jpg", ".png", ".svg", ".webp"})


class AnalysisSegment(StrictSchema):
    role: Literal["hook", "context", "evidence", "conclusion"]
    duration_seconds: float = Field(gt=0, le=45)
    heading: str = Field(min_length=1, max_length=60)
    narration: str = Field(min_length=1, max_length=280)
    visual_path: str | None = Field(default=None, max_length=300)
    visual_kind: Literal["original_diagram", "operator_owned"] | None = None
    visual_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def visual_provenance_is_complete(self) -> "AnalysisSegment":
        fields = (self.visual_path, self.visual_kind, self.visual_sha256)
        if any(value is not None for value in fields) and not all(
            value is not None for value in fields
        ):
            raise ValueError("visual path, kind, and checksum must be supplied together")
        return self


class OriginalAnalysisManifest(StrictSchema):
    source_type: Literal["original_analysis"] = "original_analysis"
    episode_id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{2,63}$")
    title: str = Field(min_length=1, max_length=100)
    duration_seconds: float = Field(ge=60, le=90)
    cadence: Literal["weekly"] = "weekly"
    series: str = Field(min_length=1, max_length=80)
    voice_kind: Literal["operator_recorded"] = "operator_recorded"
    voice_path: str = Field(min_length=1, max_length=300)
    voice_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    fact_check_references: list[str] = Field(min_length=1, max_length=20)
    segments: list[AnalysisSegment] = Field(min_length=4, max_length=4)

    @field_validator("fact_check_references")
    @classmethod
    def references_are_specific(cls, values: list[str]) -> list[str]:
        cleaned = [value.strip() for value in values if value.strip()]
        if len(cleaned) != len(values):
            raise ValueError("fact-check references cannot be blank")
        return cleaned

    @model_validator(mode="after")
    def validate_structure(self) -> "OriginalAnalysisManifest":
        if [segment.role for segment in self.segments] != [
            "hook",
            "context",
            "evidence",
            "conclusion",
        ]:
            raise ValueError("segments must be hook, context, evidence, conclusion")
        if self.segments[0].duration_seconds > 2:
            raise ValueError("the hook must finish within the first two seconds")
        total = sum(segment.duration_seconds for segment in self.segments)
        if abs(total - self.duration_seconds) > 0.01:
            raise ValueError("segment durations must equal the episode duration")
        return self


def load_and_validate_manifest(path: Path) -> tuple[OriginalAnalysisManifest, Path]:
    requested_path = path.expanduser()
    if requested_path.is_symlink() or not requested_path.is_file():
        raise ValueError("analysis manifest must be a regular file")
    manifest_path = requested_path.resolve(strict=True)
    manifest = OriginalAnalysisManifest.model_validate_json(
        manifest_path.read_text(encoding="utf-8")
    )
    root = manifest_path.parent
    if Path(manifest.voice_path).suffix.casefold() not in _VOICE_SUFFIXES:
        raise ValueError("operator voice must use AAC, M4A, MP3, or WAV")
    _validate_owned_asset(root, manifest.voice_path, manifest.voice_sha256)
    for segment in manifest.segments:
        if segment.visual_path is not None and segment.visual_sha256 is not None:
            if Path(segment.visual_path).suffix.casefold() not in _VISUAL_SUFFIXES:
                raise ValueError("analysis visuals must use JPEG, PNG, SVG, or WebP")
            _validate_owned_asset(root, segment.visual_path, segment.visual_sha256)
    return manifest, root


def render_original_analysis(
    manifest_path: Path,
    output_path: Path,
    *,
    project_dir: Path,
) -> dict[str, object]:
    manifest, root = load_and_validate_manifest(manifest_path)
    destination = output_path.expanduser().resolve()
    provenance_path = destination.with_suffix(destination.suffix + ".provenance.json")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists() or provenance_path.exists():
        raise FileExistsError("analysis output or provenance sidecar already exists")
    with tempfile.TemporaryDirectory(prefix="aap-original-analysis-") as temporary:
        staging = Path(temporary)
        voice_name = f"voice{Path(manifest.voice_path).suffix.lower()}"
        shutil.copyfile(root / manifest.voice_path, staging / voice_name)
        segments: list[dict[str, object]] = []
        for index, segment in enumerate(manifest.segments):
            visual_name = None
            if segment.visual_path is not None:
                visual_name = f"visual-{index}{Path(segment.visual_path).suffix.lower()}"
                shutil.copyfile(root / segment.visual_path, staging / visual_name)
            segments.append(
                {
                    "role": segment.role,
                    "durationSeconds": segment.duration_seconds,
                    "heading": segment.heading,
                    "narration": segment.narration,
                    "visualSrc": visual_name,
                }
            )
        job = {
            "compositionId": "OriginalAnalysis",
            "outputPath": str(destination),
            "publicDir": str(staging),
            "inputProps": {
                "title": manifest.title,
                "series": manifest.series,
                "durationSeconds": manifest.duration_seconds,
                "voiceSrc": voice_name,
                "segments": segments,
            },
            "timeoutMs": 20 * 60 * 1000,
            "concurrency": 1,
            "x264Preset": "medium",
        }
        job_path = staging / "job.json"
        job_path.write_text(json.dumps(job), encoding="utf-8")
        node = resolve_executable("node")
        script = project_dir / "scripts" / "renderEdit.mjs"
        try:
            result = subprocess.run(
                (node, str(script), str(job_path)),
                cwd=project_dir,
                env=minimal_subprocess_environment("node"),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=21 * 60,
                check=False,
            )
            if result.returncode != 0:
                raise RuntimeError("original analysis render failed")
            lines = result.stdout.strip().splitlines()
            payload = json.loads(lines[-1]) if lines else {}
            if payload.get("status") != "success" or not destination.is_file():
                raise RuntimeError(
                    "original analysis renderer did not produce an output"
                )
            with provenance_path.open("x", encoding="utf-8") as handle:
                json.dump(manifest.model_dump(mode="json"), handle, indent=2)
                handle.write("\n")
        except (json.JSONDecodeError, subprocess.SubprocessError) as exc:
            destination.unlink(missing_ok=True)
            provenance_path.unlink(missing_ok=True)
            raise RuntimeError("original analysis render failed") from exc
        except Exception:
            destination.unlink(missing_ok=True)
            provenance_path.unlink(missing_ok=True)
            raise
    return {
        "output": str(destination),
        "provenance": str(provenance_path),
        "episode_id": manifest.episode_id,
    }


def _validate_owned_asset(root: Path, relative: str, expected_sha256: str) -> None:
    candidate = Path(relative)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise ValueError("analysis assets must use safe manifest-relative paths")
    path = root / candidate
    current = root
    for part in candidate.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"analysis asset is missing or unsafe: {relative}")
    try:
        resolved = path.resolve(strict=True)
        resolved.relative_to(root)
    except (FileNotFoundError, ValueError):
        raise ValueError(f"analysis asset is missing or unsafe: {relative}") from None
    if not resolved.is_file():
        raise ValueError(f"analysis asset is missing or unsafe: {relative}")
    digest = hashlib.sha256(resolved.read_bytes()).hexdigest()
    if digest != expected_sha256:
        raise ValueError(f"analysis asset checksum mismatch: {relative}")
