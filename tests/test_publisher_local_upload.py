"""Hermetic tests for local-file publishing request shapes.

These drive the YouTube resumable upload and the TikTok FILE_UPLOAD init/PUT
against a mock transport to verify the requests we build. They do NOT verify
real provider acceptance or that a post goes live — that needs real OAuth tokens
and would publish publicly, so it can only be checked by the operator.
"""

from __future__ import annotations

import json
from typing import Callable

import httpx
import pytest

from config import Settings
from models import (
    OptimizedMetadata,
    Platform,
    PublicationState,
    TikTokCreatorOptions,
    TikTokPostConsent,
    YouTubeChannelIdentity,
    YouTubePostDisclosure,
    YouTubePlaylist,
)
from services.publisher import (
    YOUTUBE_MAX_STALLED_CHUNK_ATTEMPTS,
    YOUTUBE_PROCESSING_POLL_CEILING_SECONDS,
    TikTokPublisher,
    YouTubeShortsPublisher,
    enforce_visibility_policy,
)


def _live_settings(tmp_path, **overrides) -> Settings:
    base = dict(
        mock_mode=False,
        mock_telegram=False,
        telegram_allowed_user_ids={1},
        source_rights_confirmed=True,
        approved_source_accounts={"example_creator_i"},
        provider_upload_dns_validation_enabled=False,
        publisher_allow_test_endpoints=True,
        youtube_expected_channel_id="UC0000000000000000000000",
        youtube_upload_host_suffixes={"example"},
        tiktok_upload_host_suffixes={"example"},
        render_output_dir=tmp_path,
        _env_file=None,
    )
    base.update(overrides)
    return Settings(**base)


def _creator_options() -> TikTokCreatorOptions:
    return TikTokCreatorOptions(
        creator_username="creator",
        creator_nickname="Creator",
        privacy_level_options=["PUBLIC_TO_EVERYONE", "SELF_ONLY"],
        comment_disabled=False,
        duet_disabled=False,
        stitch_disabled=False,
        max_video_post_duration_sec=600,
    )


def _channel_identity() -> YouTubeChannelIdentity:
    return YouTubeChannelIdentity(
        channel_id="UC0000000000000000000000",
        channel_title="Alcaraz Channel",
        custom_url="@alcaraz",
    )


def _consent(**overrides: object) -> TikTokPostConsent:
    values: dict[str, object] = {
        "confirmed": True,
        "privacy_level": "SELF_ONLY",
    }
    values.update(overrides)
    return TikTokPostConsent(**values)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_tiktok_creator_options_ignore_unowned_provider_fields(tmp_path) -> None:
    settings = _live_settings(tmp_path, tiktok_access_token="tok")
    response_data = _creator_options().model_dump(mode="json")
    response_data["creator_avatar_url"] = "https://example.com/avatar.png"

    def handler(request: httpx.Request) -> httpx.Response:
        assert "creator_info/query" in request.url.path
        return httpx.Response(200, json={"data": response_data})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    publisher = TikTokPublisher(settings=settings, client=client)

    options = await publisher.fetch_creator_options()
    await publisher.aclose()

    assert options == _creator_options()


@pytest.mark.asyncio
async def test_youtube_uploads_local_file_in_chunks(tmp_path) -> None:
    video = tmp_path / "render.mp4"
    video.write_bytes(b"A" * 600_000)
    settings = _live_settings(
        tmp_path,
        youtube_access_token="tok",
        youtube_chunk_size_bytes=256 * 1024,
    )

    puts: list[tuple[str, int]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/channels"):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "UC0000000000000000000000",
                            "snippet": {
                                "title": "Alcaraz Channel",
                                "customUrl": "@alcaraz",
                            },
                        }
                    ]
                },
            )
        if request.method == "POST" and request.url.path.endswith("/videos"):
            assert request.headers["X-Upload-Content-Length"] == "600000"
            assert json.loads(request.content)["status"]["privacyStatus"] == "private"
            return httpx.Response(
                200,
                headers={"Location": "https://upload.example/session"},
                json={},
            )
        if request.method == "PUT":
            assert request.headers["Authorization"] == "Bearer tok"
            assert request.headers["Content-Type"] == "video/mp4"
            content_range = request.headers["Content-Range"]
            puts.append((content_range, len(request.content)))
            total = int(content_range.split("/")[1])
            end = int(content_range.split(" ")[1].split("-")[1].split("/")[0])
            if end + 1 >= total:
                return httpx.Response(200, json={"id": "vid-xyz"})
            return httpx.Response(308)
        if request.method == "GET" and request.url.path.endswith("/videos"):
            assert request.headers["Authorization"] == "Bearer tok"
            return httpx.Response(
                200,
                json={"items": [{"processingDetails": {"processingStatus": "succeeded"}}]},
            )
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    metadata = OptimizedMetadata(
        platform=Platform.YOUTUBE_SHORTS,
        title="Alcaraz",
        caption="clean return",
        hashtags=["#tennis"],
    )
    publisher = YouTubeShortsPublisher(settings=settings, client=client)

    result = await publisher.publish_short(
        str(video),
        metadata,
        approved_channel_identity=_channel_identity(),
    )
    await publisher.aclose()

    assert str(result.share_url) == "https://youtube.com/shorts/vid-xyz"
    assert len(puts) == 3
    assert sum(size for _, size in puts) == 600_000
    assert puts[0][0] == "bytes 0-262143/600000"
    assert puts[-1][0].endswith("/600000")


def _youtube_session_handler(
    content_put: Callable[[httpx.Request, str], httpx.Response],
) -> Callable[[httpx.Request], httpx.Response]:
    """Serve the identity/session/processing calls and delegate the content PUTs."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/channels"):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "UC0000000000000000000000",
                            "snippet": {
                                "title": "Alcaraz Channel",
                                "customUrl": "@alcaraz",
                            },
                        }
                    ]
                },
            )
        if request.method == "POST" and request.url.path.endswith("/videos"):
            return httpx.Response(
                200,
                headers={"Location": "https://upload.example/session"},
                json={},
            )
        if request.method == "PUT":
            content_range = request.headers["Content-Range"]
            if content_range.startswith("bytes */"):
                # Status query: 308 without a Range header means nothing persisted.
                return httpx.Response(308)
            return content_put(request, content_range)
        if request.method == "GET" and request.url.path.endswith("/videos"):
            return httpx.Response(
                200,
                json={"items": [{"processingDetails": {"processingStatus": "succeeded"}}]},
            )
        return httpx.Response(404)

    return handler


@pytest.mark.asyncio
async def test_youtube_first_chunk_blip_replays_instead_of_reconciling(tmp_path) -> None:
    video = tmp_path / "render.mp4"
    video.write_bytes(b"A" * 300_000)
    settings = _live_settings(
        tmp_path,
        youtube_access_token="tok",
        youtube_chunk_size_bytes=256 * 1024,
    )

    ranges: list[str] = []

    def content_put(request: httpx.Request, content_range: str) -> httpx.Response:
        ranges.append(content_range)
        if len(ranges) == 1:
            raise httpx.ConnectError("connection reset")
        total = int(content_range.split("/")[1])
        end = int(content_range.split(" ")[1].split("-")[1].split("/")[0])
        if end + 1 >= total:
            return httpx.Response(200, json={"id": "vid-blip"})
        return httpx.Response(308)

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(_youtube_session_handler(content_put))
    )
    metadata = OptimizedMetadata(
        platform=Platform.YOUTUBE_SHORTS,
        title="Alcaraz",
        caption="clean return",
        hashtags=["#tennis"],
    )
    publisher = YouTubeShortsPublisher(settings=settings, client=client)

    result = await publisher.publish_short(
        str(video),
        metadata,
        approved_channel_identity=_channel_identity(),
    )
    await publisher.aclose()

    assert str(result.share_url) == "https://youtube.com/shorts/vid-blip"
    assert ranges[0] == "bytes 0-262143/300000"
    assert ranges[1] == "bytes 0-262143/300000"
    assert ranges[-1] == "bytes 262144-299999/300000"


@pytest.mark.asyncio
async def test_youtube_processing_poll_backs_off_to_a_ceiling(tmp_path, monkeypatch) -> None:
    settings = _live_settings(tmp_path, youtube_access_token="tok")
    statuses = ["processing"] * 8 + ["succeeded"]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"items": [{"processingDetails": {"processingStatus": statuses.pop(0)}}]},
        )

    delays: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        delays.append(seconds)

    monkeypatch.setattr("services.publisher.asyncio.sleep", fake_sleep)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    publisher = YouTubeShortsPublisher(settings=settings, client=client)

    await publisher._wait_for_youtube_processing("vid-xyz")
    await publisher.aclose()

    assert delays[:4] == [5.0, 10.0, 20.0, 30.0]
    assert max(delays) == YOUTUBE_PROCESSING_POLL_CEILING_SECONDS
    assert len(delays) == 8
    assert not statuses


@pytest.mark.asyncio
async def test_youtube_session_that_never_persists_bytes_fails_closed(tmp_path) -> None:
    video = tmp_path / "render.mp4"
    video.write_bytes(b"A" * 300_000)
    settings = _live_settings(
        tmp_path,
        youtube_access_token="tok",
        youtube_chunk_size_bytes=256 * 1024,
    )

    ranges: list[str] = []

    def content_put(request: httpx.Request, content_range: str) -> httpx.Response:
        ranges.append(content_range)
        raise httpx.ConnectError("connection reset")

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(_youtube_session_handler(content_put))
    )
    metadata = OptimizedMetadata(
        platform=Platform.YOUTUBE_SHORTS,
        title="Alcaraz",
        caption="clean return",
        hashtags=["#tennis"],
    )
    publisher = YouTubeShortsPublisher(settings=settings, client=client)

    with pytest.raises(RuntimeError, match="stopped accepting bytes"):
        await publisher.publish_short(
            str(video),
            metadata,
            approved_channel_identity=_channel_identity(),
        )
    await publisher.aclose()

    assert len(ranges) == YOUTUBE_MAX_STALLED_CHUNK_ATTEMPTS


@pytest.mark.asyncio
async def test_tiktok_file_upload_init_and_put(tmp_path) -> None:
    video = tmp_path / "render.mp4"
    video.write_bytes(b"B" * 10_000)
    settings = _live_settings(
        tmp_path,
        tiktok_access_token="tok",
        tiktok_publish_enabled=True,
        tiktok_post_options_confirmed=True,
        tiktok_client_audited=True,
        tiktok_privacy_level="PUBLIC_TO_EVERYONE",
        allow_public_posts=True,
        tiktok_allow_comment=True,
        tiktok_allow_duet=True,
        tiktok_allow_stitch=True,
        tiktok_commercial_content_disclosure=True,
        tiktok_brand_organic_toggle=True,
    )

    init_bodies: list[dict] = []
    put_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and "creator_info/query" in request.url.path:
            return httpx.Response(200, json={"data": _creator_options().model_dump(mode="json")})
        if request.method == "POST" and "publish/video/init" in request.url.path:
            init_bodies.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "data": {
                        "publish_id": "pub-1",
                        "upload_url": "https://tiktok-upload.example/put",
                    }
                },
            )
        if request.method == "PUT":
            put_requests.append(request)
            return httpx.Response(201)
        if request.method == "POST" and "publish/status/fetch" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "status": "PUBLISH_COMPLETE",
                        "publicaly_available_post_id": ["post-1"],
                    }
                },
            )
        if request.method == "POST" and "video/query" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "videos": [
                            {
                                "id": "post-1",
                                "share_url": "https://www.tiktok.com/@creator/video/post-1",
                            }
                        ]
                    }
                },
            )
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    metadata = OptimizedMetadata(
        platform=Platform.TIKTOK,
        title="Alcaraz",
        caption="Great point — timing or movement?",
        hashtags=["#tennis"],
    )
    publisher = TikTokPublisher(settings=settings, client=client)

    result = await publisher.publish_video(
        str(video),
        metadata,
        approved_creator_options=_creator_options(),
        approved_post_consent=_consent(
            privacy_level="PUBLIC_TO_EVERYONE",
            allow_comment=True,
            allow_duet=True,
            allow_stitch=True,
            commercial_content_disclosure=True,
            brand_organic_toggle=True,
            ai_generated_content=True,
        ),
        is_first_post=False,
    )
    await publisher.aclose()

    assert str(result.share_url) == "https://www.tiktok.com/@creator/video/post-1"
    source_info = init_bodies[0]["source_info"]
    post_info = init_bodies[0]["post_info"]
    assert post_info["privacy_level"] == "PUBLIC_TO_EVERYONE"
    assert post_info["disable_comment"] is False
    assert post_info["disable_duet"] is False
    assert post_info["disable_stitch"] is False
    assert post_info["brand_organic_toggle"] is True
    assert post_info["brand_content_toggle"] is False
    assert post_info["is_aigc"] is True
    assert source_info["source"] == "FILE_UPLOAD"
    assert source_info["video_size"] == 10_000
    assert source_info["total_chunk_count"] == 1
    put = put_requests[0]
    assert put.headers["Content-Range"] == "bytes 0-9999/10000"
    assert "authorization" not in put.headers


@pytest.mark.asyncio
async def test_tiktok_publish_disabled_fails_fast(tmp_path) -> None:
    video = tmp_path / "render.mp4"
    video.write_bytes(b"B" * 10_000)
    settings = _live_settings(tmp_path, tiktok_access_token="tok")  # enabled defaults False

    metadata = OptimizedMetadata(
        platform=Platform.TIKTOK,
        title="Alcaraz",
        caption="Great point",
        hashtags=["#tennis"],
    )
    publisher = TikTokPublisher(settings=settings)

    with pytest.raises(ValueError, match="TikTok publishing is disabled"):
        await publisher.publish_video(str(video), metadata)

    await publisher.aclose()


def test_tiktok_rejects_privacy_not_offered_by_creator(tmp_path) -> None:
    settings = _live_settings(
        tmp_path,
        tiktok_access_token="tok",
        tiktok_publish_enabled=True,
        tiktok_post_options_confirmed=True,
        tiktok_client_audited=True,
        tiktok_privacy_level="PUBLIC_TO_EVERYONE",
        allow_public_posts=True,
    )
    publisher = object.__new__(TikTokPublisher)
    publisher.settings = settings
    private_only = _creator_options().model_copy(
        update={"privacy_level_options": ["SELF_ONLY"]}
    )

    with pytest.raises(ValueError, match="privacy level"):
        publisher._approved_post_info(
            private_only,
            _consent(privacy_level="PUBLIC_TO_EVERYONE"),
        )


def test_tiktok_http_200_error_payload_fails_closed() -> None:
    with pytest.raises(RuntimeError, match="scope_not_authorized"):
        TikTokPublisher._tiktok_data(
            {
                "data": {},
                "error": {"code": "scope_not_authorized"},
            },
            context="creator info",
        )


def test_tiktok_branded_content_rejects_self_only_privacy() -> None:
    with pytest.raises(ValueError, match="branded content requires"):
        _consent(
            commercial_content_disclosure=True,
            brand_content_toggle=True,
        )


def test_public_youtube_rejected_at_config_without_opt_in(tmp_path) -> None:
    with pytest.raises(ValueError, match="ALLOW_PUBLIC_POSTS"):
        _live_settings(
            tmp_path,
            youtube_access_token="tok",
            youtube_privacy_status="public",
        )


def test_public_tiktok_rejected_at_config_without_opt_in(tmp_path) -> None:
    with pytest.raises(ValueError, match="ALLOW_PUBLIC_POSTS"):
        _live_settings(
            tmp_path,
            tiktok_privacy_level="PUBLIC_TO_EVERYONE",
        )


@pytest.mark.asyncio
async def test_youtube_first_post_public_refused_even_with_opt_in(tmp_path) -> None:
    settings = _live_settings(
        tmp_path,
        youtube_access_token="tok",
        youtube_privacy_status="public",
        allow_public_posts=True,
    )

    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(500)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    metadata = OptimizedMetadata(
        platform=Platform.YOUTUBE_SHORTS,
        title="Alcaraz",
        caption="clean return",
        hashtags=["#tennis"],
    )
    publisher = YouTubeShortsPublisher(settings=settings, client=client)

    # Enforcement precedes validate_local_video_source, so the file need not exist.
    with pytest.raises(ValueError, match="first authorized post"):
        await publisher.publish_short(
            str(tmp_path / "missing.mp4"),
            metadata,
            is_first_post=True,
        )
    await publisher.aclose()

    assert requests == []


def test_established_youtube_destination_can_explicitly_skip_private_canary(
    tmp_path,
) -> None:
    settings = _live_settings(
        tmp_path,
        youtube_access_token="tok",
        youtube_privacy_status="public",
        allow_public_posts=True,
        publisher_require_private_first_post=False,
    )

    enforce_visibility_policy(
        settings,
        Platform.YOUTUBE_SHORTS,
        is_first_post=True,
    )


def test_private_first_override_requires_public_master_opt_in(tmp_path) -> None:
    with pytest.raises(ValueError, match="ALLOW_PUBLIC_POSTS"):
        _live_settings(
            tmp_path,
            publisher_require_private_first_post=False,
        )


@pytest.mark.asyncio
async def test_youtube_public_allowed_after_first_post(tmp_path) -> None:
    video = tmp_path / "render.mp4"
    video.write_bytes(b"A" * 300_000)
    settings = _live_settings(
        tmp_path,
        youtube_access_token="tok",
        youtube_privacy_status="public",
        allow_public_posts=True,
        youtube_chunk_size_bytes=256 * 1024,
    )

    session_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/channels"):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "UC0000000000000000000000",
                            "snippet": {
                                "title": "Alcaraz Channel",
                                "customUrl": "@alcaraz",
                            },
                        }
                    ]
                },
            )
        if request.method == "POST" and request.url.path.endswith("/videos"):
            session_requests.append(request)
            return httpx.Response(
                200,
                headers={"Location": "https://upload.example/session"},
                json={},
            )
        if request.method == "PUT":
            content_range = request.headers["Content-Range"]
            total = int(content_range.split("/")[1])
            end = int(content_range.split(" ")[1].split("-")[1].split("/")[0])
            if end + 1 >= total:
                return httpx.Response(200, json={"id": "vid-pub"})
            return httpx.Response(308)
        if request.method == "GET" and request.url.path.endswith("/videos"):
            return httpx.Response(
                200,
                json={"items": [{"processingDetails": {"processingStatus": "succeeded"}}]},
            )
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    metadata = OptimizedMetadata(
        platform=Platform.YOUTUBE_SHORTS,
        title="Alcaraz",
        caption="clean return",
        hashtags=["#tennis"],
    )
    publisher = YouTubeShortsPublisher(settings=settings, client=client)

    result = await publisher.publish_short(
        str(video),
        metadata,
        approved_channel_identity=_channel_identity(),
        is_first_post=False,
    )
    await publisher.aclose()

    assert str(result.share_url) == "https://youtube.com/shorts/vid-pub"
    assert json.loads(session_requests[0].content)["status"]["privacyStatus"] == "public"


@pytest.mark.asyncio
async def test_youtube_revalidate_rights_blocks_upload(tmp_path) -> None:
    video = tmp_path / "render.mp4"
    video.write_bytes(b"A" * 300_000)
    settings = _live_settings(
        tmp_path,
        youtube_access_token="tok",
        youtube_privacy_status="public",
        allow_public_posts=True,
        youtube_chunk_size_bytes=256 * 1024,
    )

    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(500)

    def deny() -> None:
        raise PermissionError("grant revoked mid-flight")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    metadata = OptimizedMetadata(
        platform=Platform.YOUTUBE_SHORTS,
        title="Alcaraz",
        caption="clean return",
        hashtags=["#tennis"],
    )
    publisher = YouTubeShortsPublisher(settings=settings, client=client)

    with pytest.raises(PermissionError, match="grant revoked"):
        await publisher.publish_short(
            str(video),
            metadata,
            approved_channel_identity=_channel_identity(),
            is_first_post=False,
            revalidate_rights=deny,
        )
    await publisher.aclose()

    assert requests == []


@pytest.mark.asyncio
async def test_youtube_channel_change_blocks_upload_session(tmp_path) -> None:
    video = tmp_path / "render.mp4"
    video.write_bytes(b"A" * 300_000)
    settings = _live_settings(tmp_path, youtube_access_token="tok")
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": "channel-2",
                        "snippet": {"title": "Different Channel"},
                    }
                ]
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    metadata = OptimizedMetadata(
        platform=Platform.YOUTUBE_SHORTS,
        title="Alcaraz",
        caption="clean return",
    )
    publisher = YouTubeShortsPublisher(settings=settings, client=client)

    with pytest.raises(ValueError, match="YOUTUBE_EXPECTED_CHANNEL_ID"):
        await publisher.publish_short(
            str(video),
            metadata,
            approved_channel_identity=_channel_identity(),
        )
    await publisher.aclose()

    assert len(requests) == 1
    assert requests[0].url.path.endswith("/channels")


@pytest.mark.asyncio
async def test_youtube_missing_expected_channel_blocks_live_identity_query(
    tmp_path,
) -> None:
    settings = _live_settings(
        tmp_path,
        youtube_access_token="tok",
        youtube_expected_channel_id=None,
    )
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": "UC0000000000000000000000",
                        "snippet": {
                            "title": "Alcaraz Channel",
                            "customUrl": "@alcaraz",
                        },
                    }
                ]
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    publisher = YouTubeShortsPublisher(settings=settings, client=client)

    with pytest.raises(ValueError, match="requires YOUTUBE_EXPECTED_CHANNEL_ID"):
        await publisher.fetch_channel_identity()
    await publisher.aclose()

    assert len(requests) == 1


@pytest.mark.asyncio
async def test_tiktok_self_only_first_post_ok(tmp_path) -> None:
    video = tmp_path / "render.mp4"
    video.write_bytes(b"B" * 10_000)
    settings = _live_settings(
        tmp_path,
        tiktok_access_token="tok",
        tiktok_publish_enabled=True,
        tiktok_post_options_confirmed=True,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and "creator_info/query" in request.url.path:
            return httpx.Response(200, json={"data": _creator_options().model_dump(mode="json")})
        if request.method == "POST" and "publish/video/init" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "publish_id": "pub-1",
                        "upload_url": "https://tiktok-upload.example/put",
                    }
                },
            )
        if request.method == "PUT":
            return httpx.Response(201)
        if request.method == "POST" and "publish/status/fetch" in request.url.path:
            return httpx.Response(
                200,
                json={"data": {"status": "PUBLISH_COMPLETE"}},
            )
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    metadata = OptimizedMetadata(
        platform=Platform.TIKTOK,
        title="Alcaraz",
        caption="Great point — timing or movement?",
        hashtags=["#tennis"],
    )
    publisher = TikTokPublisher(settings=settings, client=client)

    result = await publisher.publish_video(
        str(video),
        metadata,
        approved_creator_options=_creator_options(),
        approved_post_consent=_consent(),
        is_first_post=True,
    )
    await publisher.aclose()

    assert result.state.value == "completed"
    assert result.publication_id == "pub-1"
    assert result.post_id is None
    assert result.share_url is None


@pytest.mark.asyncio
async def test_tiktok_revalidate_rights_blocks_upload(tmp_path) -> None:
    video = tmp_path / "render.mp4"
    video.write_bytes(b"B" * 10_000)
    settings = _live_settings(
        tmp_path,
        tiktok_access_token="tok",
        tiktok_publish_enabled=True,
        tiktok_post_options_confirmed=True,
    )

    writes: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and "creator_info/query" in request.url.path:
            return httpx.Response(200, json={"data": _creator_options().model_dump(mode="json")})
        if request.method == "POST" and "publish/video/init" in request.url.path:
            writes.append("init")
            return httpx.Response(
                200,
                json={
                    "data": {
                        "publish_id": "pub-1",
                        "upload_url": "https://tiktok-upload.example/put",
                    }
                },
            )
        if request.method == "PUT":
            writes.append("put")
            return httpx.Response(201)
        return httpx.Response(404)

    def deny() -> None:
        raise PermissionError("grant revoked mid-flight")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    metadata = OptimizedMetadata(
        platform=Platform.TIKTOK,
        title="Alcaraz",
        caption="Great point",
        hashtags=["#tennis"],
    )
    publisher = TikTokPublisher(settings=settings, client=client)

    with pytest.raises(PermissionError, match="grant revoked"):
        await publisher.publish_video(
            str(video),
            metadata,
            approved_creator_options=_creator_options(),
            approved_post_consent=_consent(),
            is_first_post=True,
            revalidate_rights=deny,
        )
    await publisher.aclose()

    assert writes == []


@pytest.mark.asyncio
async def test_unaudited_tiktok_rejects_public_per_run_consent(tmp_path) -> None:
    video = tmp_path / "render.mp4"
    video.write_bytes(b"B" * 10_000)
    settings = _live_settings(
        tmp_path,
        tiktok_access_token="tok",
        tiktok_publish_enabled=True,
        tiktok_post_options_confirmed=True,
        allow_public_posts=True,
    )
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(500)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    publisher = TikTokPublisher(settings=settings, client=client)
    metadata = OptimizedMetadata(
        platform=Platform.TIKTOK,
        title="Alcaraz",
        caption="Great point",
    )

    with pytest.raises(ValueError, match="unaudited TikTok clients"):
        await publisher.publish_video(
            str(video),
            metadata,
            approved_creator_options=_creator_options(),
            approved_post_consent=_consent(privacy_level="PUBLIC_TO_EVERYONE"),
            is_first_post=False,
        )
    await publisher.aclose()

    assert requests == []


@pytest.mark.asyncio
async def test_youtube_description_carries_the_grant_attribution(tmp_path) -> None:
    video = tmp_path / "render.mp4"
    video.write_bytes(b"A" * 10_000)
    settings = _live_settings(tmp_path, youtube_access_token="tok")
    snippets: list[dict] = []

    def content_put(request: httpx.Request, _content_range: str) -> httpx.Response:
        return httpx.Response(200, json={"id": "vid-attribution"})

    session_handler = _youtube_session_handler(content_put)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/videos"):
            snippets.append(json.loads(request.content)["snippet"])
        return session_handler(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    metadata = OptimizedMetadata(
        platform=Platform.YOUTUBE_SHORTS,
        title="Alcaraz",
        caption="clean return",
        hashtags=["#tennis"],
        source_credit="Source: @example_creator_b on YouTube",
        attribution="Clip via @example_creator_b",
    )
    publisher = YouTubeShortsPublisher(settings=settings, client=client)

    result = await publisher.publish_short(
        str(video),
        metadata,
        approved_channel_identity=_channel_identity(),
    )
    await publisher.aclose()

    assert str(result.share_url) == "https://youtube.com/shorts/vid-attribution"
    assert "Source: @example_creator_b on YouTube" in snippets[0]["description"]
    assert "Clip via @example_creator_b" in snippets[0]["description"]


@pytest.mark.asyncio
async def test_youtube_upload_declares_the_settable_video_details(tmp_path) -> None:
    video = tmp_path / "render.mp4"
    video.write_bytes(b"A" * 10_000)
    settings = _live_settings(tmp_path, youtube_access_token="tok")
    bodies: list[dict] = []

    def content_put(request: httpx.Request, _content_range: str) -> httpx.Response:
        return httpx.Response(200, json={"id": "vid-details"})

    session_handler = _youtube_session_handler(content_put)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/videos"):
            bodies.append(json.loads(request.content))
        return session_handler(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    metadata = OptimizedMetadata(
        platform=Platform.YOUTUBE_SHORTS,
        title="Alcaraz",
        caption="clean return",
        hashtags=["#tennis", "#shorts"],
    )
    publisher = YouTubeShortsPublisher(settings=settings, client=client)

    await publisher.publish_short(
        str(video),
        metadata,
        approved_channel_identity=_channel_identity(),
        post_disclosure=YouTubePostDisclosure(
            contains_synthetic_media=True,
            reason="Test render contains synthesized replacement pixels.",
        ),
    )
    await publisher.aclose()

    assert bodies[0]["snippet"]["categoryId"] == "20"
    assert bodies[0]["snippet"]["defaultLanguage"] == "en-US"
    assert bodies[0]["snippet"]["defaultAudioLanguage"] == "en-US"
    assert bodies[0]["status"] == {
        "privacyStatus": "private",
        "selfDeclaredMadeForKids": False,
        "containsSyntheticMedia": True,
        "license": "youtube",
        "embeddable": True,
    }


@pytest.mark.asyncio
async def test_youtube_upload_files_the_video_in_its_playlist(tmp_path) -> None:
    video = tmp_path / "render.mp4"
    video.write_bytes(b"A" * 10_000)
    settings = _live_settings(
        tmp_path,
        youtube_access_token="tok",
        youtube_playlist_id_next_gen="PLnextgen",
        youtube_playlist_filing_enabled=True,
    )
    playlist_bodies: list[dict] = []

    def content_put(request: httpx.Request, _content_range: str) -> httpx.Response:
        return httpx.Response(200, json={"id": "vid-playlist"})

    session_handler = _youtube_session_handler(content_put)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/playlistItems"):
            playlist_bodies.append(json.loads(request.content))
            return httpx.Response(200, json={"id": "plitem-1"})
        return session_handler(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    metadata = OptimizedMetadata(
        platform=Platform.YOUTUBE_SHORTS,
        title="Alcaraz",
        caption="clean return",
        hashtags=["#tennis", "#shorts"],
        playlist=YouTubePlaylist.NEXT_GEN,
    )
    publisher = YouTubeShortsPublisher(settings=settings, client=client)

    result = await publisher.publish_short(
        str(video),
        metadata,
        approved_channel_identity=_channel_identity(),
    )
    await publisher.aclose()

    assert playlist_bodies[0]["snippet"] == {
        "playlistId": "PLnextgen",
        "resourceId": {"kind": "youtube#video", "videoId": "vid-playlist"},
    }
    assert result.playlist is YouTubePlaylist.NEXT_GEN
    assert result.playlist_error is None


@pytest.mark.asyncio
async def test_youtube_upload_survives_a_rejected_playlist_call(tmp_path) -> None:
    """A published video is not failed, or reported as filed, over a playlist."""

    video = tmp_path / "render.mp4"
    video.write_bytes(b"A" * 10_000)
    settings = _live_settings(
        tmp_path,
        youtube_access_token="tok",
        youtube_playlist_id_next_gen="PLnextgen",
        youtube_playlist_filing_enabled=True,
    )

    def content_put(request: httpx.Request, _content_range: str) -> httpx.Response:
        return httpx.Response(200, json={"id": "vid-playlist-denied"})

    session_handler = _youtube_session_handler(content_put)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/playlistItems"):
            return httpx.Response(403, json={"error": {"message": "insufficient scope"}})
        return session_handler(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    metadata = OptimizedMetadata(
        platform=Platform.YOUTUBE_SHORTS,
        title="Alcaraz",
        caption="clean return",
        hashtags=["#tennis", "#shorts"],
        playlist=YouTubePlaylist.NEXT_GEN,
    )
    publisher = YouTubeShortsPublisher(settings=settings, client=client)

    result = await publisher.publish_short(
        str(video),
        metadata,
        approved_channel_identity=_channel_identity(),
    )
    await publisher.aclose()

    assert str(result.share_url) == "https://youtube.com/shorts/vid-playlist-denied"
    assert result.playlist is None
    assert "HTTP 403" in result.playlist_error


@pytest.mark.asyncio
async def test_youtube_upload_reports_an_unconfigured_playlist(tmp_path) -> None:
    video = tmp_path / "render.mp4"
    video.write_bytes(b"A" * 10_000)
    settings = _live_settings(
        tmp_path,
        youtube_access_token="tok",
        youtube_playlist_filing_enabled=True,
    )
    playlist_calls: list[httpx.Request] = []

    def content_put(request: httpx.Request, _content_range: str) -> httpx.Response:
        return httpx.Response(200, json={"id": "vid-unconfigured"})

    session_handler = _youtube_session_handler(content_put)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/playlistItems"):
            playlist_calls.append(request)
        return session_handler(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    metadata = OptimizedMetadata(
        platform=Platform.YOUTUBE_SHORTS,
        title="Alcaraz",
        caption="clean return",
        hashtags=["#tennis", "#shorts"],
        playlist=YouTubePlaylist.GOAT_MOMENTS,
    )
    publisher = YouTubeShortsPublisher(settings=settings, client=client)

    result = await publisher.publish_short(
        str(video),
        metadata,
        approved_channel_identity=_channel_identity(),
    )
    await publisher.aclose()

    assert playlist_calls == []
    assert result.playlist is None
    assert result.playlist_error == "no playlist ID configured for goat_moments"


@pytest.mark.asyncio
async def test_tiktok_caption_carries_the_grant_attribution(tmp_path) -> None:
    video = tmp_path / "render.mp4"
    video.write_bytes(b"B" * 10_000)
    settings = _live_settings(
        tmp_path,
        tiktok_access_token="tok",
        tiktok_publish_enabled=True,
        tiktok_post_options_confirmed=True,
    )

    init_bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and "creator_info/query" in request.url.path:
            return httpx.Response(200, json={"data": _creator_options().model_dump(mode="json")})
        if request.method == "POST" and "publish/video/init" in request.url.path:
            init_bodies.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "data": {
                        "publish_id": "pub-1",
                        "upload_url": "https://tiktok-upload.example/put",
                    }
                },
            )
        if request.method == "PUT":
            return httpx.Response(201)
        if request.method == "POST" and "publish/status/fetch" in request.url.path:
            return httpx.Response(200, json={"data": {"status": "PUBLISH_COMPLETE"}})
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    metadata = OptimizedMetadata(
        platform=Platform.TIKTOK,
        title="Alcaraz",
        caption="Great point - timing or movement?",
        hashtags=["#tennis"],
        attribution="Clip via @example_creator_b",
    )
    publisher = TikTokPublisher(settings=settings, client=client)

    result = await publisher.publish_video(
        str(video),
        metadata,
        approved_creator_options=_creator_options(),
        approved_post_consent=_consent(),
        is_first_post=True,
    )
    await publisher.aclose()

    assert result.publication_id == "pub-1"
    # The hook owns the one line TikTok shows before the "more" tap; the tags and
    # the grant credit sit below it.
    assert init_bodies[0]["post_info"]["title"] == (
        "Great point - timing or movement?\n\n#tennis\nClip via @example_creator_b"
    )


@pytest.mark.asyncio
async def test_tiktok_refuses_to_drop_attribution_that_does_not_fit(tmp_path) -> None:
    """The credit is a licence condition, so an over-length caption must fail."""

    video = tmp_path / "render.mp4"
    video.write_bytes(b"B" * 10_000)
    settings = _live_settings(
        tmp_path,
        tiktok_access_token="tok",
        tiktok_publish_enabled=True,
        tiktok_post_options_confirmed=True,
    )
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(500)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    metadata = OptimizedMetadata(
        platform=Platform.TIKTOK,
        title="Alcaraz",
        caption="A" * 2_195,
        attribution="Clip via @example_creator_b",
    )
    publisher = TikTokPublisher(settings=settings, client=client)

    with pytest.raises(ValueError, match="required source attribution"):
        await publisher.publish_video(
            str(video),
            metadata,
            approved_creator_options=_creator_options(),
            approved_post_consent=_consent(),
            is_first_post=True,
        )
    await publisher.aclose()

    assert requests == []


def _youtube_upload_handler(
    playlist_calls: list[dict],
    *,
    playlist_status: int = 200,
) -> Callable[[httpx.Request], httpx.Response]:
    """Drive a whole successful YouTube upload, recording playlist inserts."""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path.endswith("/channels"):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "UC0000000000000000000000",
                            "snippet": {"title": "Alcaraz Channel", "customUrl": "@alcaraz"},
                        }
                    ]
                },
            )
        if request.method == "POST" and path.endswith("/playlistItems"):
            playlist_calls.append(json.loads(request.content))
            if playlist_status != 200:
                return httpx.Response(playlist_status, json={"error": {"message": "nope"}})
            return httpx.Response(200, json={"id": "plitem"})
        if request.method == "POST" and path.endswith("/videos"):
            return httpx.Response(
                200, headers={"Location": "https://upload.example/session"}, json={}
            )
        if request.method == "PUT":
            return httpx.Response(200, json={"id": "vid-xyz"})
        if request.method == "GET" and path.endswith("/videos"):
            return httpx.Response(
                200,
                json={"items": [{"processingDetails": {"processingStatus": "succeeded"}}]},
            )
        return httpx.Response(404)

    return handler


@pytest.mark.asyncio
async def test_a_published_short_is_filed_into_the_playlists_its_title_earns(
    tmp_path,
) -> None:
    """A published Short is filed into the one playlist its subject earns.

    A cross-era title joins both, because those head-to-head clips are the
    channel's best performers and filing them under one era hides them.
    """

    video = tmp_path / "render.mp4"
    video.write_bytes(b"A" * 1024)
    settings = _live_settings(
        tmp_path,
        youtube_access_token="tok",
        youtube_playlist_id_goat_moments="PL_goat",
        youtube_playlist_id_next_gen="PL_nextgen",
        youtube_playlist_filing_enabled=True,
    )
    calls: list[dict] = []
    client = httpx.AsyncClient(transport=httpx.MockTransport(_youtube_upload_handler(calls)))
    metadata = OptimizedMetadata(
        platform=Platform.YOUTUBE_SHORTS,
        title="Nadal vs Alcaraz: epic rally",
        playlist=YouTubePlaylist.NEXT_GEN,
        caption="clean return",
        hashtags=["#tennis"],
    )
    publisher = YouTubeShortsPublisher(settings=settings, client=client)

    result = await publisher.publish_short(
        str(video), metadata, approved_channel_identity=_channel_identity()
    )
    await publisher.aclose()

    assert str(result.share_url) == "https://youtube.com/shorts/vid-xyz"
    # One playlist, not both: Next Gen wins a mixed draw, which is what that
    # playlist promises. Filing the same video twice was the rejected option.
    assert [c["snippet"]["playlistId"] for c in calls] == ["PL_nextgen"]
    assert calls[0]["snippet"]["resourceId"] == {
        "kind": "youtube#video",
        "videoId": "vid-xyz",
    }


@pytest.mark.asyncio
async def test_a_playlist_refusal_never_fails_a_video_that_published(
    tmp_path,
) -> None:
    """Filing is a nicety; the upload is the product.

    The granted token holds youtube.upload, which does not permit
    playlistItems.insert, so until the operator re-authorizes every insert
    returns 403. That must not turn a live post into a failed run - the ledger
    would mark the source unusable forever.
    """

    video = tmp_path / "render.mp4"
    video.write_bytes(b"A" * 1024)
    settings = _live_settings(
        tmp_path,
        youtube_access_token="tok",
        youtube_playlist_id_goat_moments="PL_goat",
        youtube_playlist_filing_enabled=True,
    )
    calls: list[dict] = []
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(_youtube_upload_handler(calls, playlist_status=403))
    )
    metadata = OptimizedMetadata(
        platform=Platform.YOUTUBE_SHORTS,
        title="Djokovic slices past",
        caption="clean return",
        hashtags=["#tennis"],
        playlist=YouTubePlaylist.GOAT_MOMENTS,
    )
    publisher = YouTubeShortsPublisher(settings=settings, client=client)

    result = await publisher.publish_short(
        str(video), metadata, approved_channel_identity=_channel_identity()
    )
    await publisher.aclose()

    assert result.publication_id == "vid-xyz"
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_no_playlist_is_configured_means_no_extra_request(tmp_path) -> None:
    video = tmp_path / "render.mp4"
    video.write_bytes(b"A" * 1024)
    settings = _live_settings(tmp_path, youtube_access_token="tok")
    calls: list[dict] = []
    client = httpx.AsyncClient(transport=httpx.MockTransport(_youtube_upload_handler(calls)))
    metadata = OptimizedMetadata(
        platform=Platform.YOUTUBE_SHORTS,
        title="Nadal vs Alcaraz",
        caption="clean return",
        hashtags=["#tennis"],
    )
    publisher = YouTubeShortsPublisher(settings=settings, client=client)

    await publisher.publish_short(
        str(video), metadata, approved_channel_identity=_channel_identity()
    )
    await publisher.aclose()

    assert calls == []


def _draft_handler(
    init_bodies: list[dict],
    put_requests: list[httpx.Request],
    *,
    status: str = "SEND_TO_USER_INBOX",
) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and "creator_info/query" in request.url.path:
            return httpx.Response(
                200, json={"data": _creator_options().model_dump(mode="json")}
            )
        if request.method == "POST" and "publish/inbox/video/init" in request.url.path:
            init_bodies.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "data": {
                        "publish_id": "v_inbox_file~v2.1",
                        "upload_url": "https://tiktok-upload.example/put",
                    }
                },
            )
        if request.method == "PUT":
            put_requests.append(request)
            return httpx.Response(201)
        if request.method == "POST" and "publish/status/fetch" in request.url.path:
            return httpx.Response(200, json={"data": {"status": status}})
        return httpx.Response(404)

    return handler


def _draft_metadata() -> OptimizedMetadata:
    return OptimizedMetadata(
        platform=Platform.TIKTOK,
        title="Alcaraz",
        caption="Great point — timing or movement?",
        hashtags=["#tennis"],
    )


@pytest.mark.asyncio
async def test_tiktok_draft_upload_sends_no_post_info(tmp_path) -> None:
    """The inbox endpoint takes source_info only.

    Caption, privacy and interactions are chosen by the creator in the app when
    they finish the post, so there is nothing for us to send and nothing to
    enforce a privacy policy against.
    """

    video = tmp_path / "render.mp4"
    video.write_bytes(b"B" * 10_000)
    settings = _live_settings(
        tmp_path,
        tiktok_access_token="tok",
        tiktok_publish_enabled=True,
        tiktok_post_options_confirmed=True,
        tiktok_draft_route_enabled=True,
    )
    init_bodies: list[dict] = []
    put_requests: list[httpx.Request] = []
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(_draft_handler(init_bodies, put_requests))
    )

    publisher = TikTokPublisher(settings=settings, client=client)
    result = await publisher.draft_video(str(video), _draft_metadata())
    await publisher.aclose()

    assert "post_info" not in init_bodies[0]
    assert init_bodies[0]["source_info"]["source"] == "FILE_UPLOAD"
    assert init_bodies[0]["source_info"]["video_size"] == 10_000
    assert result.state is PublicationState.DRAFTED
    assert result.publication_id == "v_inbox_file~v2.1"
    assert result.share_url is None
    assert put_requests[0].headers["Content-Range"] == "bytes 0-9999/10000"


@pytest.mark.asyncio
async def test_tiktok_inbox_status_exposes_completed_public_post_id(tmp_path) -> None:
    settings = _live_settings(
        tmp_path,
        tiktok_access_token="tok",
        tiktok_publish_enabled=True,
        tiktok_post_options_confirmed=True,
        tiktok_draft_route_enabled=True,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if "publish/status/fetch" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "status": "PUBLISH_COMPLETE",
                        "publicaly_available_post_id": ["post-1"],
                    }
                },
            )
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    publisher = TikTokPublisher(settings=settings, client=client)

    status = await publisher.fetch_upload_status("v_inbox_file~v2.1")
    await publisher.aclose()

    assert status == {
        "status": "PUBLISH_COMPLETE",
        "failure_reason": None,
        "post_id": "post-1",
    }


@pytest.mark.asyncio
async def test_tiktok_draft_upload_does_not_need_the_audit(tmp_path) -> None:
    """The audit gates Direct Post, not the inbox.

    Verified live on 2026-08-14: inbox init returned 200 from this unaudited
    client while Direct Post was still refusing with 403.
    """

    video = tmp_path / "render.mp4"
    video.write_bytes(b"B" * 10_000)
    settings = _live_settings(
        tmp_path,
        tiktok_access_token="tok",
        tiktok_publish_enabled=True,
        tiktok_post_options_confirmed=True,
        tiktok_draft_route_enabled=True,
        tiktok_client_audited=False,
        allow_public_posts=False,
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(_draft_handler([], [])))

    publisher = TikTokPublisher(settings=settings, client=client)
    result = await publisher.draft_video(str(video), _draft_metadata())
    await publisher.aclose()

    assert result.state is PublicationState.DRAFTED


@pytest.mark.asyncio
async def test_tiktok_draft_refuses_when_the_route_is_disabled(tmp_path) -> None:
    video = tmp_path / "render.mp4"
    video.write_bytes(b"B" * 10_000)
    settings = _live_settings(
        tmp_path,
        tiktok_access_token="tok",
        tiktok_publish_enabled=True,
        tiktok_post_options_confirmed=True,
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(_draft_handler([], [])))

    publisher = TikTokPublisher(settings=settings, client=client)
    with pytest.raises(ValueError, match="TIKTOK_DRAFT_ROUTE_ENABLED"):
        await publisher.draft_video(str(video), _draft_metadata())
    await publisher.aclose()


@pytest.mark.asyncio
async def test_tiktok_draft_still_requires_the_grant_attribution(tmp_path) -> None:
    """TikTok never receives the caption on this route.

    The creator types it in the app, so the attribution a grant requires is
    only enforceable by refusing to hand over a clip whose credit will not fit
    the caption we show them.
    """

    video = tmp_path / "render.mp4"
    video.write_bytes(b"B" * 10_000)
    settings = _live_settings(
        tmp_path,
        tiktok_access_token="tok",
        tiktok_publish_enabled=True,
        tiktok_post_options_confirmed=True,
        tiktok_draft_route_enabled=True,
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(_draft_handler([], [])))
    metadata = OptimizedMetadata(
        platform=Platform.TIKTOK,
        title="Alcaraz",
        caption="x" * 2_190,
        hashtags=[],
        attribution="credit to @someone-with-a-long-handle",
    )

    publisher = TikTokPublisher(settings=settings, client=client)
    with pytest.raises(ValueError, match="attribution"):
        await publisher.draft_video(str(video), metadata)
    await publisher.aclose()
