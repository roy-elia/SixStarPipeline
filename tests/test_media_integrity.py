"""Rendered-media duration contract tests."""

from __future__ import annotations

import pytest

import services.media_integrity as media_integrity
from config import Settings
from services.media_integrity import MediaFileInfo


def _info(duration_seconds: float) -> MediaFileInfo:
    return MediaFileInfo(
        duration_seconds=duration_seconds,
        width=1080,
        height=1920,
        fps=30,
        video_codec="h264",
        has_audio=True,
    )


@pytest.mark.asyncio
async def test_rendered_media_accepts_the_20_second_rescue_floor(
    tmp_path,
    monkeypatch,
) -> None:
    async def probe(_path, _settings):
        return _info(20.0)

    monkeypatch.setattr(media_integrity, "probe_media_file", probe)

    result = await media_integrity.validate_rendered_media(
        tmp_path / "render.mp4",
        Settings(mock_mode=True, _env_file=None),
    )

    assert result.duration_seconds == 20.0


@pytest.mark.asyncio
async def test_rendered_media_rejects_output_below_the_rescue_floor(
    tmp_path,
    monkeypatch,
) -> None:
    async def probe(_path, _settings):
        return _info(19.0)

    monkeypatch.setattr(media_integrity, "probe_media_file", probe)

    with pytest.raises(ValueError, match="outside the 20-45 second target"):
        await media_integrity.validate_rendered_media(
            tmp_path / "render.mp4",
            Settings(mock_mode=True, _env_file=None),
        )
