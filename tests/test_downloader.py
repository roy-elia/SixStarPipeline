"""Tests for local source video download behavior."""

from __future__ import annotations

import stat
from pathlib import Path

import httpx
import pytest
from tenacity import wait_none

from config import Settings
from models import Platform, SourceVideoAsset
from services.downloader import SourceDownloadService


def _settings(tmp_path) -> Settings:
    return Settings(
        mock_mode=True,
        render_output_dir=tmp_path,
        source_cache_dir=tmp_path / "cache",
        source_preview_cache_dir=tmp_path / "preview-cache",
        source_preview_max_bytes=1_048_576,
        source_url_dns_validation_enabled=False,
        tiktok_source_host_suffixes={"tiktok.com", "tiktokcdn.com", "example.com"},
        publisher_max_video_bytes=1_000_000,
        _env_file=None,
    )


def _source(url: str) -> SourceVideoAsset:
    return SourceVideoAsset(
        platform=Platform.TIKTOK,
        origin_account="example_creator_i",
        video_url=url,
        view_count=1,
        comment_count=1,
        save_count=1,
        audio_id="sound-1",
        raw_transcript="Alcaraz return winner.",
    )


@pytest.mark.asyncio
async def test_direct_mp4_download_streams_to_destination(tmp_path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "video/mp4"},
            content=b"mp4-bytes",
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = SourceDownloadService(settings=_settings(tmp_path), client=client)
    dest = tmp_path / "source.mp4"

    downloaded = await service.download_source_video(
        _source("https://cdn.example.com/video.mp4"),
        dest,
    )
    await service.aclose()

    assert downloaded == dest
    assert dest.read_bytes() == b"mp4-bytes"


@pytest.mark.asyncio
async def test_direct_non_video_response_falls_back_to_ytdlp(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "text/html"},
            content=b"<html></html>",
        )

    async def fake_ytdlp(url: str, dest) -> object:
        dest.write_bytes(b"fallback-video")
        return dest

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = SourceDownloadService(settings=_settings(tmp_path), client=client)
    monkeypatch.setattr(service, "_download_with_ytdlp", fake_ytdlp)
    dest = tmp_path / "source.mp4"

    downloaded = await service.download_source_video(
        _source("https://cdn.example.com/video.mp4"),
        dest,
    )
    await service.aclose()

    assert downloaded == dest
    assert dest.read_bytes() == b"fallback-video"


@pytest.mark.asyncio
async def test_page_url_uses_ytdlp(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    async def fake_ytdlp(url: str, dest) -> object:
        calls.append(url)
        dest.write_bytes(b"page-video")
        return dest

    service = SourceDownloadService(settings=_settings(tmp_path))
    monkeypatch.setattr(service, "_download_with_ytdlp", fake_ytdlp)
    dest = tmp_path / "source.mp4"

    downloaded = await service.download_source_video(
        _source("https://www.tiktok.com/@example_creator_i/video/123"),
        dest,
    )
    await service.aclose()

    assert downloaded == dest
    assert calls == ["https://www.tiktok.com/@example_creator_i/video/123"]
    assert dest.read_bytes() == b"page-video"


def test_ytdlp_command_uses_python_module_and_no_shell(tmp_path) -> None:
    service = SourceDownloadService(settings=_settings(tmp_path))
    command = service._yt_dlp_command(
        url="https://www.youtube.com/shorts/abc123",
        dest=tmp_path / "source.mp4",
    )

    assert command[1:3] == ["-m", "yt_dlp"]
    assert "--no-js-runtimes" in command
    assert "--socket-timeout" in command
    assert command[command.index("--socket-timeout") + 1] == "30"
    assert command[command.index("--retries") + 1] == "1"
    assert command[command.index("--fragment-retries") + 1] == "1"
    assert command[command.index("--extractor-retries") + 1] == "1"
    assert command[command.index("--file-access-retries") + 1] == "1"
    runtime_index = command.index("--js-runtimes")
    assert command[runtime_index + 1].startswith("node:/")
    assert "--no-playlist" in command
    assert "--merge-output-format" in command
    format_index = command.index("--format")
    assert "vcodec^=avc1" in command[format_index + 1]
    assert "height<=1920" in command[format_index + 1]
    assert "--match-filter" in command
    assert "vcodec!=none" in command
    assert "https://www.youtube.com/shorts/abc123" in command
    assert isinstance(command, list)


@pytest.mark.asyncio
async def test_preview_uses_separate_private_cache_and_is_discardable(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = SourceDownloadService(settings=_settings(tmp_path))
    calls: list[tuple[str, object]] = []

    async def fake_preview(url: str, dest) -> object:
        calls.append((url, dest))
        dest.write_bytes(b"preview-video")
        return dest

    monkeypatch.setattr(service, "_download_preview_uncached", fake_preview)
    source = _source("https://www.tiktok.com/@example_creator_i/video/preview123")

    first = await service.download_preview_to_cache(source)
    second = await service.download_preview_to_cache(source)

    assert first == second
    assert len(calls) == 1
    assert first.parent == (tmp_path / "preview-cache").resolve()
    assert stat.S_IMODE(first.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(first.stat().st_mode) == 0o600
    assert not service._cache_path(source).exists()

    await service.discard_preview(source)
    await service.aclose()

    assert not first.exists()


@pytest.mark.asyncio
async def test_preview_ytdlp_request_is_resolution_and_size_bounded(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = SourceDownloadService(settings=_settings(tmp_path))
    captured: dict[str, object] = {}

    async def fake_ytdlp(
        url: str,
        dest,
        *,
        format_selector: str | None = None,
        max_bytes: int | None = None,
    ) -> object:
        captured.update(
            url=url,
            dest=dest,
            format_selector=format_selector,
            max_bytes=max_bytes,
        )
        dest.write_bytes(b"preview")
        return dest

    monkeypatch.setattr(service, "_download_with_ytdlp", fake_ytdlp)
    dest = tmp_path / "preview.mp4"

    await service._download_preview_uncached(
        "https://www.youtube.com/watch?v=preview123",
        dest,
    )
    await service.aclose()

    assert "height<=360" in str(captured["format_selector"])
    assert captured["max_bytes"] == 1_048_576


@pytest.mark.asyncio
async def test_full_cache_is_reusable_only_after_success_marker(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = SourceDownloadService(settings=_settings(tmp_path))

    async def fake_download(_url: str, dest) -> object:
        dest.write_bytes(b"full-video")
        return dest

    monkeypatch.setattr(service, "_download_uncached", fake_download)
    source = _source("https://www.tiktok.com/@example_creator_i/video/approved123")

    cached = await service.download_to_cache(source)

    assert service.has_fresh_cached_source(source)
    assert not service.has_approved_cached_source(source)

    await service.mark_cached_source_approved(source)
    marker = service._approval_marker_path(source)

    assert service.has_approved_cached_source(source)
    assert stat.S_IMODE(marker.stat().st_mode) == 0o600

    await service.discard_cached_source(source)
    await service.aclose()

    assert not cached.exists()
    assert not marker.exists()


@pytest.mark.asyncio
async def test_fresh_cache_does_not_depend_on_live_dns(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = SourceDownloadService(settings=_settings(tmp_path))
    source = _source("https://www.tiktok.com/@example_creator_i/video/cached123")

    async def download(_url: str, dest: Path) -> Path:
        dest.write_bytes(b"cached-video")
        return dest

    monkeypatch.setattr(service, "_download_uncached", download)
    cached = await service.download_to_cache(source)

    async def dns_is_down(_source: SourceVideoAsset) -> None:
        raise ValueError("source URL hostname could not be resolved")

    monkeypatch.setattr(service, "_validate_source_url", dns_is_down)
    assert await service.download_to_cache(source) == cached
    await service.aclose()


@pytest.mark.asyncio
async def test_cache_miss_still_validates_before_download(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = SourceDownloadService(settings=_settings(tmp_path))
    source = _source("https://www.tiktok.com/@example_creator_i/video/missing123")

    async def reject(_source: SourceVideoAsset) -> None:
        raise ValueError("blocked source URL")

    async def unreachable(_url: str, _dest: Path) -> Path:
        raise AssertionError("download must not run before URL validation")

    monkeypatch.setattr(service, "_validate_source_url", reject)
    monkeypatch.setattr(service, "_download_uncached", unreachable)

    with pytest.raises(ValueError, match="blocked source URL"):
        await service.download_to_cache(source)
    await service.aclose()


@pytest.mark.asyncio
async def test_failed_preview_download_leaves_no_media_payload(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = SourceDownloadService(settings=_settings(tmp_path))

    async def fake_preview(_url: str, dest) -> object:
        dest.write_bytes(b"partial")
        raise RuntimeError("extractor failed")

    monkeypatch.setattr(service, "_download_preview_uncached", fake_preview)
    source = _source("https://www.tiktok.com/@example_creator_i/video/failedpreview")

    with pytest.raises(RuntimeError, match="extractor failed"):
        await service.download_preview_to_cache(source)
    await service.aclose()

    assert not service._preview_cache_path(source).exists()


_REHYDRATION_STDERR = (
    b"ERROR: [TikTok] 7543212345678901234: Unable to extract universal data for "
    b"rehydration; please report this issue on https://github.com/yt-dlp/yt-dlp"
)


class _FakeYtdlpProcess:
    def __init__(self, returncode: int, stderr: bytes) -> None:
        self.returncode = returncode
        self.stderr_payload = stderr


def _install_flaky_ytdlp(
    monkeypatch: pytest.MonkeyPatch,
    *,
    failures: int,
    stderr: bytes = _REHYDRATION_STDERR,
) -> list[str]:
    """Fake the yt-dlp subprocess seam: fail N times, then produce an MP4."""

    attempts: list[str] = []

    async def fake_spawn(command, *, runtime=None, cwd=None) -> _FakeYtdlpProcess:
        attempts.append(command[-1])
        if len(attempts) <= failures:
            return _FakeYtdlpProcess(returncode=1, stderr=stderr)
        template = command[command.index("--output") + 1]
        Path(template.replace(".%(ext)s", ".mp4")).write_bytes(b"tiktok-video")
        return _FakeYtdlpProcess(returncode=0, stderr=b"")

    async def fake_communicate(process, *, timeout_seconds, timeout_message):
        return b"", process.stderr_payload

    monkeypatch.setattr("services.downloader.spawn_process", fake_spawn)
    monkeypatch.setattr(
        "services.downloader.communicate_with_cleanup", fake_communicate
    )
    retry_controller = getattr(SourceDownloadService._download_with_ytdlp, "retry", None)
    if retry_controller is not None:
        monkeypatch.setattr(retry_controller, "wait", wait_none())
    return attempts


@pytest.mark.asyncio
async def test_transient_extractor_failure_retries_and_caches(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = SourceDownloadService(settings=_settings(tmp_path))
    attempts = _install_flaky_ytdlp(monkeypatch, failures=1)
    source = _source("https://www.tiktok.com/@example_creator_i/video/flaky123")

    cached = await service.download_to_cache(source)
    await service.aclose()

    assert len(attempts) == 2
    assert cached == service._cache_path(source)
    assert cached.read_bytes() == b"tiktok-video"


@pytest.mark.asyncio
async def test_exhausted_extractor_retries_raise_after_bounded_attempts(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = SourceDownloadService(settings=_settings(tmp_path))
    attempts = _install_flaky_ytdlp(monkeypatch, failures=10)
    source = _source("https://www.tiktok.com/@example_creator_i/video/dead123")

    with pytest.raises(RuntimeError, match="Unable to extract universal data"):
        await service.download_to_cache(source)
    await service.aclose()

    assert len(attempts) == 3
    assert not service._cache_path(source).exists()


@pytest.mark.asyncio
async def test_permanent_extractor_failure_is_not_retried(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = SourceDownloadService(settings=_settings(tmp_path))
    attempts = _install_flaky_ytdlp(
        monkeypatch,
        failures=10,
        stderr=b"ERROR: [TikTok] 123: Video unavailable",
    )
    source = _source("https://www.tiktok.com/@example_creator_i/video/gone123")

    with pytest.raises(RuntimeError, match="Video unavailable"):
        await service.download_to_cache(source)
    await service.aclose()

    assert len(attempts) == 1
