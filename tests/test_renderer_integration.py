"""Opt-in local Remotion render integration test with no external network."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest

from config import Settings
from models import (
    CreativeBrief,
    Platform,
    SourceVideoAsset,
    VideoEditClip,
    VideoEditRole,
)
from services.media_integrity import probe_media_file, sha256_file
from services.renderer import VideoRenderService


pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_RENDER_INTEGRATION") != "1",
    reason="set RUN_RENDER_INTEGRATION=1 to run the local Remotion render",
)


@pytest.mark.asyncio
async def test_real_remotion_render_is_valid_vertical_media(tmp_path) -> None:
    source_path = tmp_path / "fixture-source.mp4"
    _generate_source(source_path)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "cdn.example.com"
        return httpx.Response(
            200,
            headers={"Content-Type": "video/mp4"},
            content=source_path.read_bytes(),
        )

    project_dir = Path(__file__).resolve().parents[1] / "watermark"
    settings = Settings(
        mock_mode=True,
        mock_renderer=False,
        render_output_dir=tmp_path / "runs",
        remotion_project_dir=project_dir,
        remotion_bundle_cache_dir=project_dir / ".cache" / "remotion-bundle",
        remotion_render_lock_path=project_dir / ".cache" / "render.lock",
        source_cache_dir=tmp_path / "source-cache",
        source_url_dns_validation_enabled=False,
        youtube_source_host_suffixes={"example.com"},
        render_burn_hook_text=False,
        _env_file=None,
    )
    source = SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account="authorized_fixture",
        video_url="https://cdn.example.com/source.mp4",
        source_id="fixture-source",
        duration_seconds=30,
        view_count=500_000,
        like_count=20_000,
        comment_count=2_000,
        save_count=3_000,
        audio_id="fixture-audio",
        raw_transcript="A complete tennis rally and return winner.",
    )
    brief = CreativeBrief(
        source=source,
        hook_text="Complete return winner",
        clips=[
            VideoEditClip(start_time=0, end_time=30, overlay_text=None),
            VideoEditClip(
                start_time=28,
                end_time=30,
                overlay_text=None,
                role=VideoEditRole.REPLAY,
                playback_rate=0.8,
            ),
        ],
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async with VideoRenderService(settings=settings, client=client) as renderer:
        asset = await renderer.render_video(brief)
    await client.aclose()

    assert asset.error_message is None
    assert asset.output_path is not None
    output_path = Path(asset.output_path)
    assert asset.content_sha256 == sha256_file(output_path)
    media = await probe_media_file(output_path, settings)
    assert 32.4 <= media.duration_seconds <= 32.6
    assert (media.width, media.height) == (1080, 1920)
    assert media.has_audio is True
    # A 4:5 source must remain 4:5 (1080x1350) inside the 9:16 canvas,
    # producing 285px black bars without zooming, cropping, or stretching.
    assert _mean_luma(output_path, "1080:240:0:0") < 1
    assert _mean_luma(output_path, "1080:1200:0:360") > 10
    # The speed-adjusted trim must stay visible through the replay tail.
    assert _mean_luma(
        output_path,
        "1080:1200:0:360",
        timestamp="32.2",
    ) > 10
    # The replay must begin at the requested source timestamp, not clamp to the
    # source's final frame when playbackRate is below 1.
    assert _ssim_against_source_at(
        source_path=source_path,
        source_timestamp="28.4",
        output_path=output_path,
        output_timestamp="30.5",
    ) > 0.8

    # The job that produced this render must survive beside it: the transient
    # copy is deleted with the downloaded source, and without a durable one a
    # bad render cannot be replayed or compared against its source.
    kept_job = output_path.parent / f"{output_path.stem}.job.json"
    assert kept_job.exists()
    recorded = json.loads(kept_job.read_text(encoding="utf-8"))
    assert recorded["outputPath"] == str(output_path)
    assert [
        (clip["startInSeconds"], clip["endInSeconds"], clip["playbackRate"])
        for clip in recorded["inputProps"]["clips"]
    ] == [(0.0, 30.0, 1.0), (28.0, 30.0, 0.8)]


def _generate_source(path: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        pytest.skip("ffmpeg is unavailable")
    subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=640x800:rate=30:duration=30",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=880:sample_rate=44100:duration=30",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "32",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            "-y",
            str(path),
        ],
        check=True,
    )


def _mean_luma(path: Path, crop: str, *, timestamp: str = "5") -> float:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        pytest.skip("ffmpeg is unavailable")
    result = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "info",
            "-ss",
            timestamp,
            "-i",
            str(path),
            "-vf",
            f"crop={crop},signalstats,metadata=print",
            "-frames:v",
            "1",
            "-an",
            "-f",
            "null",
            "-",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    match = re.search(r"lavfi\.signalstats\.YAVG=(\d+(?:\.\d+)?)", result.stderr)
    if match is None:
        raise AssertionError("FFmpeg did not report crop luma")
    return float(match.group(1))


def _ssim_against_source_at(
    *,
    source_path: Path,
    source_timestamp: str,
    output_path: Path,
    output_timestamp: str,
) -> float:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        pytest.skip("ffmpeg is unavailable")
    result = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "info",
            "-ss",
            source_timestamp,
            "-i",
            str(source_path),
            "-ss",
            output_timestamp,
            "-i",
            str(output_path),
            "-filter_complex",
            (
                "[0:v]scale=1080:1350:flags=bicubic,format=yuv420p[source];"
                "[1:v]crop=1080:1350:0:285,format=yuv420p[rendered];"
                "[source][rendered]ssim"
            ),
            "-frames:v",
            "1",
            "-an",
            "-f",
            "null",
            "-",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    match = re.search(r"All:(\d+(?:\.\d+)?)", result.stderr)
    if match is None:
        raise AssertionError("FFmpeg did not report SSIM")
    return float(match.group(1))
