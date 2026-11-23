"""Tests for the bounded TikTok file-upload timeout override."""

from __future__ import annotations

import httpx
import pytest

from config import Settings
from services.publisher import TikTokPublisher


@pytest.mark.asyncio
async def test_tiktok_file_upload_uses_dedicated_write_timeout(tmp_path) -> None:
    video = tmp_path / "render.mp4"
    video.write_bytes(b"A" * 100)
    settings = Settings(
        mock_mode=False,
        mock_telegram=False,
        telegram_allowed_user_ids={1},
        publisher_allow_test_endpoints=True,
        source_rights_confirmed=True,
        approved_source_accounts={"example_creator_i"},
        tiktok_publish_enabled=True,
        tiktok_post_options_confirmed=True,
        tiktok_upload_timeout_seconds=321,
        _env_file=None,
    )
    observed: dict[str, object] = {}

    class CapturingClient:
        async def put(self, *_args: object, **kwargs: object) -> httpx.Response:
            observed["timeout"] = kwargs["timeout"]
            request = httpx.Request("PUT", "https://example.com/upload")
            return httpx.Response(201, request=request)

    publisher = TikTokPublisher(settings=settings, client=CapturingClient())
    await publisher._upload_tiktok_file(
        video,
        upload_url="https://example.com/upload",
        video_size=video.stat().st_size,
    )

    timeout = observed["timeout"]
    assert isinstance(timeout, httpx.Timeout)
    assert timeout.write == 321
    assert timeout.connect == settings.request_timeout_seconds
    await publisher.aclose()
