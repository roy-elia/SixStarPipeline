"""Content hashing and ffprobe validation for rendered media files."""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from config import Settings
from models import (
    MAX_TARGET_RENDER_SECONDS,
    MIN_TARGET_RENDER_SECONDS,
    RENDER_DURATION_TOLERANCE_SECONDS,
    VERTICAL_HEIGHT,
    VERTICAL_WIDTH,
)
from services.subprocess_security import communicate_with_cleanup, spawn_process


@dataclass(frozen=True)
class MediaFileInfo:
    duration_seconds: float
    width: int
    height: int
    fps: float
    video_codec: str
    has_audio: bool


def sha256_file(path: Path) -> str:
    """Hash a local file without loading it into memory."""

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def require_matching_sha256(path: Path, expected_sha256: str | None) -> str:
    """Fail closed when local media bytes differ from the approved digest."""

    if not expected_sha256:
        raise ValueError("rendered asset is missing its approval digest")
    actual_sha256 = sha256_file(path)
    if actual_sha256 != expected_sha256:
        raise ValueError("rendered asset changed after it was created or approved")
    return actual_sha256


async def validate_rendered_media(path: Path, settings: Settings) -> MediaFileInfo:
    """Require a decodable 9:16 render with the configured duration bounds."""

    info = await probe_media_file(path, settings)
    if not (
        MIN_TARGET_RENDER_SECONDS - RENDER_DURATION_TOLERANCE_SECONDS
        <= info.duration_seconds
        <= MAX_TARGET_RENDER_SECONDS + RENDER_DURATION_TOLERANCE_SECONDS
    ):
        raise ValueError("rendered video duration is outside the 20-45 second target")
    if (info.width, info.height) != (VERTICAL_WIDTH, VERTICAL_HEIGHT):
        raise ValueError("rendered video must be exactly 1080x1920")
    if info.fps < settings.source_min_fps:
        raise ValueError("rendered video frame rate is too low")
    if info.video_codec not in {"h264", "hevc", "av1"}:
        raise ValueError("rendered video codec is not supported for publishing")
    if not info.has_audio:
        raise ValueError("rendered video must contain an audio stream")
    return info


async def probe_media_file(path: Path, settings: Settings) -> MediaFileInfo:
    """Read media stream facts through an isolated ffprobe subprocess."""

    command = [
        settings.ffprobe_bin,
        "-v",
        "error",
        "-show_entries",
        (
            "format=duration:stream=codec_type,codec_name,width,height,r_frame_rate:"
            "stream_tags=rotate:stream_side_data=rotation"
        ),
        "-of",
        "json",
        str(path),
    ]
    process = await spawn_process(command)
    stdout, _stderr = await communicate_with_cleanup(
        process,
        timeout_seconds=settings.source_analysis_timeout_seconds,
        timeout_message="ffprobe timed out",
    )
    if process.returncode != 0:
        raise ValueError("media file is not decodable")

    try:
        payload = json.loads(stdout.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError("ffprobe returned invalid JSON") from exc
    streams = payload.get("streams") if isinstance(payload, dict) else None
    if not isinstance(streams, list):
        raise ValueError("media file contains no streams")
    video_stream = next(
        (
            stream
            for stream in streams
            if isinstance(stream, dict) and stream.get("codec_type") == "video"
        ),
        None,
    )
    if video_stream is None:
        raise ValueError("media file contains no video stream")

    width = int(video_stream.get("width") or 0)
    height = int(video_stream.get("height") or 0)
    if abs(_rotation_degrees(video_stream)) % 180 == 90:
        width, height = height, width
    format_payload = payload.get("format") if isinstance(payload, dict) else None
    format_payload = format_payload if isinstance(format_payload, dict) else {}
    return MediaFileInfo(
        duration_seconds=float(format_payload.get("duration") or 0),
        width=width,
        height=height,
        fps=_parse_frame_rate(video_stream.get("r_frame_rate")),
        video_codec=str(video_stream.get("codec_name") or ""),
        has_audio=any(
            isinstance(stream, dict) and stream.get("codec_type") == "audio"
            for stream in streams
        ),
    )


def _parse_frame_rate(value: Any) -> float:
    text = str(value or "0")
    if "/" in text:
        numerator, denominator = text.split("/", 1)
        denominator_value = float(denominator)
        return float(numerator) / denominator_value if denominator_value else 0.0
    return float(text)


def _rotation_degrees(stream: dict[str, Any]) -> int:
    tags = stream.get("tags") if isinstance(stream.get("tags"), dict) else {}
    if tags.get("rotate") is not None:
        return int(float(tags["rotate"]))
    side_data = stream.get("side_data_list")
    if isinstance(side_data, list):
        for item in side_data:
            if isinstance(item, dict) and item.get("rotation") is not None:
                return int(float(item["rotation"]))
    return 0
