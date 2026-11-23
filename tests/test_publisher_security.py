"""Security tests for local rendered-video validation before publishing."""

from __future__ import annotations

import os

import pytest

from config import Settings
from services.publisher import TikTokPublisher, validate_local_video_source


def _settings(tmp_path, max_bytes: int = 500 * 1024 * 1024) -> Settings:
    return Settings(
        render_output_dir=tmp_path,
        publisher_max_video_bytes=max_bytes,
        _env_file=None,
    )


def _write_mp4(path, size: int = 4096):
    path.write_bytes(b"\x00" * size)
    return path


def test_accepts_valid_mp4_inside_root(tmp_path) -> None:
    video = _write_mp4(tmp_path / "render.mp4")
    resolved = validate_local_video_source(str(video), _settings(tmp_path))
    assert resolved == video.resolve()


def test_rejects_path_traversal_outside_root(tmp_path) -> None:
    with pytest.raises(ValueError):
        validate_local_video_source(
            str(tmp_path / ".." / "escape.mp4"), _settings(tmp_path)
        )


def test_rejects_absolute_path_outside_root(tmp_path) -> None:
    with pytest.raises(ValueError):
        validate_local_video_source("/etc/hosts", _settings(tmp_path))


def test_rejects_symlink_escaping_root(tmp_path) -> None:
    secret = _write_mp4(tmp_path.parent / "secret.mp4")
    link = tmp_path / "link.mp4"
    os.symlink(secret, link)
    try:
        with pytest.raises(ValueError):
            validate_local_video_source(str(link), _settings(tmp_path))
    finally:
        secret.unlink()


def test_rejects_missing_file(tmp_path) -> None:
    with pytest.raises(ValueError):
        validate_local_video_source(str(tmp_path / "nope.mp4"), _settings(tmp_path))


def test_rejects_empty_file(tmp_path) -> None:
    empty = tmp_path / "empty.mp4"
    empty.write_bytes(b"")
    with pytest.raises(ValueError):
        validate_local_video_source(str(empty), _settings(tmp_path))


def test_rejects_oversize_file(tmp_path) -> None:
    big = _write_mp4(tmp_path / "big.mp4", size=1_100_000)
    with pytest.raises(ValueError):
        validate_local_video_source(str(big), _settings(tmp_path, max_bytes=1_000_000))


def test_rejects_non_mp4_suffix(tmp_path) -> None:
    other = _write_mp4(tmp_path / "render.mov")
    with pytest.raises(ValueError):
        validate_local_video_source(str(other), _settings(tmp_path))


def test_live_settings_reject_nonofficial_credential_api_host(tmp_path) -> None:
    with pytest.raises(ValueError, match="official HTTPS API host"):
        Settings(
            mock_mode=False,
            mock_telegram=False,
            telegram_allowed_user_ids={1},
            source_rights_confirmed=True,
            approved_source_accounts={"example_creator_i"},
            tiktok_api_base_url="https://publisher-proxy.example/v2",
            render_output_dir=tmp_path,
            _env_file=None,
        )


def test_runtime_pin_rejects_tampered_credential_api_host(tmp_path) -> None:
    settings = Settings(
        mock_mode=False,
        mock_telegram=False,
        telegram_allowed_user_ids={1},
        source_rights_confirmed=True,
        approved_source_accounts={"example_creator_i"},
        render_output_dir=tmp_path,
        _env_file=None,
    ).model_copy(
        update={"tiktok_api_base_url": "https://publisher-proxy.example/v2"}
    )
    publisher = object.__new__(TikTokPublisher)
    publisher.settings = settings

    with pytest.raises(ValueError, match="official HTTPS API host"):
        publisher._tiktok_url("/v2/post/publish/status/fetch/")
