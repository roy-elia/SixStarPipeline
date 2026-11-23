"""Time the source watermark timing analysis against every cached source.

Eight renders in two days failed with "source watermark timing analysis timed
out" after 120 seconds, on four distinct sources, both attempts each. Hand
benchmarks of the same ffmpeg filter finished in under two seconds -- but every
one of them ran against a finished 1080x1920 render, never against a real
download. This runs the analysis through the production code path (same binary
resolution, same stripped environment, same reader) against the actual cached
sources, and reports what each one costs.

Read-only: nothing is written, no source is modified, no secret is printed.
"""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import sys
import time
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
SECTION = "=" * 72
# Well past the 120s production timeout, so a slow source reports its real cost
# instead of just confirming that it is slow.
PROBE_TIMEOUT_SECONDS = 900.0


def _section(title: str) -> None:
    print(f"\n{SECTION}\n{title}\n{SECTION}")


def _candidate_source_dirs() -> list[Path]:
    """Every plausible home for the source cache, configured or relocated."""

    found: list[Path] = []
    try:
        from config import get_settings

        configured = Path(get_settings().source_cache_dir).expanduser()
        if not configured.is_absolute():
            configured = PROJECT_DIR / configured
        found.append(configured)
    except Exception as exc:  # pragma: no cover - diagnostics never fail closed
        print(f"could not read source_cache_dir from settings: {exc!r}")
    found.extend(sorted(PROJECT_DIR.glob("runs/**/sources")))
    unique: list[Path] = []
    for path in found:
        if path.is_dir() and path not in unique:
            unique.append(path)
    return unique


def _media_facts(path: Path) -> str:
    command = [
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height,r_frame_rate,codec_name",
        "-show_entries", "format=duration,size",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path),
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"ffprobe failed: {exc!r}"
    if result.returncode != 0:
        return f"ffprobe rc={result.returncode}"
    return " ".join(result.stdout.split())


def _failed_source_ids() -> list[str]:
    """Source ids of runs whose render failed, straight from the audit trail."""

    root = PROJECT_DIR / "runs" / ".alcaraz-attack-pipeline-audit"
    ids: set[str] = set()
    if not root.is_dir():
        return []
    for events in root.glob("*/events.jsonl"):
        try:
            text = events.read_text(encoding="utf-8")
        except OSError:
            continue
        if "render_failed" not in text:
            continue
        ids.update(re.findall(r'"source_id":\s*"([^"]{1,60})"', text))
    return sorted(ids)


def _mask_filter() -> str:
    from services.renderer import (
        _WATERMARK_SCAN_FPS,
        _WATERMARK_SCAN_HEIGHT,
        _WATERMARK_SCAN_WIDTH,
        _WATERMARK_SCAN_X,
        _WATERMARK_SCAN_Y,
    )

    return (
        "scale=1080:1920:force_original_aspect_ratio=decrease,"
        "pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black,"
        f"fps={_WATERMARK_SCAN_FPS},"
        f"crop={_WATERMARK_SCAN_WIDTH}:{_WATERMARK_SCAN_HEIGHT}:"
        f"{_WATERMARK_SCAN_X}:{_WATERMARK_SCAN_Y},"
        "format=yuv444p,"
        "geq=lum='if(gt(lum(X,Y),170)*lt(abs(cb(X,Y)-128),40)*"
        "lt(abs(cr(X,Y)-128),40),255,0)':cb=128:cr=128,format=gray"
    )


async def _time_analysis(source: Path) -> str:
    from config import get_settings
    from services.subprocess_security import communicate_with_cleanup, spawn_process

    settings = get_settings()
    command = [
        settings.ffmpeg_bin, "-hide_banner", "-loglevel", "error",
        "-i", str(source), "-vf", _mask_filter(), "-an",
        "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1",
    ]
    started = time.monotonic()
    try:
        process = await spawn_process(command)
        stdout, stderr = await communicate_with_cleanup(
            process,
            timeout_seconds=PROBE_TIMEOUT_SECONDS,
            timeout_message="analysis timed out",
        )
    except TimeoutError:
        return f"TIMED OUT after {time.monotonic() - started:.1f}s"
    except Exception as exc:
        return f"failed after {time.monotonic() - started:.1f}s: {exc!r}"
    elapsed = time.monotonic() - started
    verdict = "  <-- would blow the 120s production timeout" if elapsed > 120 else ""
    return (
        f"{elapsed:7.2f}s  rc={process.returncode}  "
        f"{len(stdout):>12,d} bytes{verdict}"
        + (f"  stderr={stderr[:120]!r}" if stderr else "")
    )


async def main() -> int:
    _section("source cache")
    dirs = _candidate_source_dirs()
    if not dirs:
        print("no source cache directory found")
    sources: list[Path] = []
    for directory in dirs:
        print(f"\n{directory}")
        entries = sorted(p for p in directory.iterdir() if p.is_file())
        if not entries:
            print("  (empty)")
        for entry in entries:
            print(f"  {entry.name:<40} {_media_facts(entry)}")
            if entry.suffix.lower() in {".mp4", ".mov", ".mkv", ".webm"}:
                sources.append(entry)

    _section("sources whose render failed, per the audit trail")
    failed = _failed_source_ids()
    print("\n".join(failed) if failed else "none recorded")

    if not sources:
        _section("verdict")
        print(
            "No cached source survives to measure -- the 24h TTL has already\n"
            "swept them. Re-run this the next time a render fails, while the\n"
            "download is still cached."
        )
        return 0

    _section("analysis cost per cached source (production code path)")
    print("ffprobe columns: codec width height fps duration size\n")
    for source in sources:
        print(f"{source.name}\n  {await _time_analysis(source)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
