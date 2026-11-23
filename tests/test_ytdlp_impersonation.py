"""Opt-in TikTok browser impersonation for yt-dlp, which must fail closed."""

from __future__ import annotations

import importlib.util

import pytest

from config import Settings
from models import PipelineState, Platform
from services import ytdlp_impersonation
from services.downloader import SourceDownloadService
from services.preflight import PreflightService
from services.scraper import ScraperService
from services.ytdlp_impersonation import (
    YtDlpImpersonationUnavailableError,
    is_tiktok_url,
    tiktok_impersonation_args,
)


TIKTOK_VIDEO = "https://www.tiktok.com/@example_creator_i/video/123"
YOUTUBE_VIDEO = "https://www.youtube.com/shorts/abc123"


def _settings(tmp_path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "mock_mode": True,
        "render_output_dir": tmp_path,
        "source_cache_dir": tmp_path / "cache",
        "scraper_cache_dir": tmp_path / "scraper-cache",
        "tiktok_discovery_provider": "yt_dlp",
        "_env_file": None,
    }
    values.update(overrides)
    return Settings(**values)


def _curl_cffi_installed(monkeypatch: pytest.MonkeyPatch, installed: bool) -> None:
    real_find_spec = importlib.util.find_spec

    def fake_find_spec(name: str, *args: object, **kwargs: object) -> object:
        if name == "curl_cffi":
            return object() if installed else None
        return real_find_spec(name, *args, **kwargs)

    monkeypatch.setattr(ytdlp_impersonation.importlib.util, "find_spec", fake_find_spec)


def test_impersonation_defaults_off(tmp_path) -> None:
    assert Settings(_env_file=None).tiktok_download_impersonation_enabled is False
    assert tiktok_impersonation_args(_settings(tmp_path), TIKTOK_VIDEO) == []


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (TIKTOK_VIDEO, True),
        ("https://vm.tiktok.com/ZMabc/", True),
        ("https://tiktok.com/@a", True),
        (YOUTUBE_VIDEO, False),
        ("https://tiktok.com.example.net/video", False),
        ("https://nottiktok.com/video", False),
    ],
)
def test_only_tiktok_hosts_are_impersonated(url: str, expected: bool) -> None:
    assert is_tiktok_url(url) is expected


def test_enabled_impersonation_targets_chrome_for_tiktok_only(
    monkeypatch,
    tmp_path,
) -> None:
    _curl_cffi_installed(monkeypatch, True)
    settings = _settings(tmp_path, tiktok_download_impersonation_enabled=True)

    assert tiktok_impersonation_args(settings, TIKTOK_VIDEO) == ["--impersonate", "chrome"]
    assert tiktok_impersonation_args(settings, YOUTUBE_VIDEO) == []


def test_enabled_impersonation_without_curl_cffi_raises(monkeypatch, tmp_path) -> None:
    _curl_cffi_installed(monkeypatch, False)
    settings = _settings(tmp_path, tiktok_download_impersonation_enabled=True)

    with pytest.raises(YtDlpImpersonationUnavailableError, match="curl_cffi"):
        tiktok_impersonation_args(settings, TIKTOK_VIDEO)
    # Non-TikTok work is unaffected by the missing dependency.
    assert tiktok_impersonation_args(settings, YOUTUBE_VIDEO) == []


def test_download_command_impersonates_tiktok_before_the_url(monkeypatch, tmp_path) -> None:
    _curl_cffi_installed(monkeypatch, True)
    service = SourceDownloadService(
        settings=_settings(tmp_path, tiktok_download_impersonation_enabled=True)
    )

    command = service._yt_dlp_command(url=TIKTOK_VIDEO, dest=tmp_path / "source.mp4")

    index = command.index("--impersonate")
    assert command[index + 1] == "chrome"
    assert command[-1] == TIKTOK_VIDEO
    assert index < len(command) - 1


def test_download_command_is_unchanged_when_disabled(tmp_path) -> None:
    service = SourceDownloadService(settings=_settings(tmp_path))

    command = service._yt_dlp_command(url=TIKTOK_VIDEO, dest=tmp_path / "source.mp4")

    assert "--impersonate" not in command


def test_download_command_fails_closed_without_curl_cffi(monkeypatch, tmp_path) -> None:
    _curl_cffi_installed(monkeypatch, False)
    service = SourceDownloadService(
        settings=_settings(tmp_path, tiktok_download_impersonation_enabled=True)
    )

    with pytest.raises(YtDlpImpersonationUnavailableError):
        service._yt_dlp_command(url=TIKTOK_VIDEO, dest=tmp_path / "source.mp4")


@pytest.mark.asyncio
async def test_stream_probe_impersonates_tiktok(monkeypatch, tmp_path) -> None:
    _curl_cffi_installed(monkeypatch, True)
    settings = _settings(
        tmp_path,
        tiktok_download_impersonation_enabled=True,
        source_url_dns_validation_enabled=False,
        tiktok_source_host_suffixes={"tiktok.com"},
    )
    service = SourceDownloadService(settings=settings)
    commands: list[list[str]] = []

    class FinishedProcess:
        returncode = 0

    async def fake_spawn(command: list[str], **_kwargs: object) -> FinishedProcess:
        commands.append(command)
        return FinishedProcess()

    async def fake_communicate(*_args: object, **_kwargs: object) -> tuple[bytes, bytes]:
        return b"avc1\n", b""

    monkeypatch.setattr("services.downloader.spawn_process", fake_spawn)
    monkeypatch.setattr("services.downloader.communicate_with_cleanup", fake_communicate)
    from services.downloader import SourceVideoAsset

    source = SourceVideoAsset(
        platform=Platform.TIKTOK,
        origin_account="example_creator_i",
        video_url=TIKTOK_VIDEO,
        source_id="123",
        duration_seconds=36,
        view_count=250_000,
        comment_count=100,
        save_count=0,
        audio_id="123",
        raw_transcript="Alcaraz wins a long rally.",
    )

    assert await service.has_video_stream(source) is True
    await service.aclose()

    assert len(commands) == 1
    assert commands[0][commands[0].index("--impersonate") + 1] == "chrome"
    assert commands[0][-1] == TIKTOK_VIDEO


def test_tiktok_discovery_command_impersonates_when_enabled(monkeypatch, tmp_path) -> None:
    _curl_cffi_installed(monkeypatch, True)
    service = ScraperService(
        settings=_settings(
            tmp_path,
            mock_scraper=False,
            scraper_provider="apify",
            tiktok_download_impersonation_enabled=True,
        )
    )

    command = service._ytdlp_tiktok_discovery_command("@example_creator_e")

    assert command[command.index("--impersonate") + 1] == "chrome"
    assert command[-2:] == ["--", "https://www.tiktok.com/@example_creator_e"]


def test_tiktok_discovery_command_fails_closed_without_curl_cffi(
    monkeypatch,
    tmp_path,
) -> None:
    _curl_cffi_installed(monkeypatch, False)
    service = ScraperService(
        settings=_settings(
            tmp_path,
            mock_scraper=False,
            scraper_provider="apify",
            tiktok_download_impersonation_enabled=True,
        )
    )

    with pytest.raises(YtDlpImpersonationUnavailableError):
        service._ytdlp_tiktok_discovery_command("@example_creator_e")


def _tiktok_state() -> PipelineState:
    return PipelineState(
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        target_accounts=["example_creator_i"],
    )


@pytest.mark.asyncio
async def test_preflight_blocks_the_cycle_without_curl_cffi(monkeypatch, tmp_path) -> None:
    _curl_cffi_installed(monkeypatch, False)
    settings = _settings(
        tmp_path,
        mock_renderer=False,
        tiktok_download_impersonation_enabled=True,
    )
    monkeypatch.setattr(PreflightService, "_validate_local_renderer", lambda self: None)

    async with PreflightService(settings=settings) as preflight:
        with pytest.raises(ValueError, match="curl_cffi"):
            await preflight.validate(_tiktok_state())


@pytest.mark.asyncio
async def test_preflight_reports_available_impersonation(monkeypatch, tmp_path) -> None:
    _curl_cffi_installed(monkeypatch, True)
    settings = _settings(
        tmp_path,
        mock_renderer=False,
        tiktok_download_impersonation_enabled=True,
    )
    monkeypatch.setattr(PreflightService, "_validate_local_renderer", lambda self: None)

    async with PreflightService(settings=settings) as preflight:
        checks = await preflight.validate(_tiktok_state())

    assert "TikTok browser impersonation available" in checks


@pytest.mark.asyncio
async def test_preflight_ignores_impersonation_for_other_sources(
    monkeypatch,
    tmp_path,
) -> None:
    _curl_cffi_installed(monkeypatch, False)
    settings = _settings(
        tmp_path,
        mock_renderer=False,
        tiktok_download_impersonation_enabled=True,
    )
    monkeypatch.setattr(PreflightService, "_validate_local_renderer", lambda self: None)
    state = PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        target_accounts=["example_creator_i"],
    )

    async with PreflightService(settings=settings) as preflight:
        checks = await preflight.validate(state)

    assert "TikTok browser impersonation available" not in checks
