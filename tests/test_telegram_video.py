"""Hermetic tests for the Telegram sendVideo approval flow.

These verify the SHAPE of the requests we build (multipart video upload, inline
keyboard, caption limit, and oversize fail-closed behavior) using a mock transport. They do NOT
verify real Telegram delivery, which needs a live bot token + chat and cannot be
exercised here.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

import services.telegram as telegram_module
from config import Settings
from models import Platform
from services.media_integrity import MediaFileInfo, sha256_file
from services.reviewer_feedback import TelegramReviewOutcome
from services.telegram import (
    HumanApprovalService,
    TELEGRAM_CAPTION_LIMIT,
    TelegramAuthError,
    _raise_for_telegram_status,
)


def _settings(tmp_path, **overrides) -> Settings:
    base = dict(
        mock_mode=False,
        mock_telegram=False,
        mock_publisher=True,
        telegram_bot_token="123:secret",
        telegram_chat_id="-100999",
        telegram_allowed_user_ids={42},
        render_output_dir=tmp_path,
        telegram_poll_lock_path=tmp_path / "poll.lock",
        # The approval wait now rides the shared update cursor, so an
        # unset path here would read and write the production registry.
        telegram_review_registry_path=tmp_path / "telegram_reviews.sqlite",
        _env_file=None,
    )
    base.update(overrides)
    return Settings(**base)


def _mp4(tmp_path, size: int = 2048):
    path = tmp_path / "render.mp4"
    path.write_bytes(b"\x00" * size)
    return path


def test_caption_stays_within_limit_and_has_no_url() -> None:
    caption = HumanApprovalService._build_approval_caption("x" * 5000)
    assert len(caption) <= TELEGRAM_CAPTION_LIMIT
    assert "http" not in caption


def test_truncated_caption_is_marked_and_points_at_the_details_message() -> None:
    caption = HumanApprovalService._build_approval_caption("x" * 5000)
    assert "…" in caption
    assert "exact post details are in the reply below" in caption


def test_short_caption_is_not_marked_as_truncated() -> None:
    caption = HumanApprovalService._build_approval_caption("Hook: test")
    assert "…" not in caption


def test_sandbox_label_comes_from_settings_not_the_process_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MOCK_PUBLISHER", raising=False)

    sandbox = HumanApprovalService._build_approval_caption(
        "Hook: test", Platform.TIKTOK, is_sandbox=True
    )
    live = HumanApprovalService._build_approval_caption(
        "Hook: test", Platform.TIKTOK, is_sandbox=False
    )

    assert "[SANDBOX MOCK]" in sandbox
    assert "[SANDBOX MOCK]" not in live


def test_approval_details_fail_closed_instead_of_truncating() -> None:
    with pytest.raises(ValueError, match="message limit"):
        HumanApprovalService._build_approval_text("x" * 5000)


def test_tiktok_publish_keyboard_uses_opaque_callback_id() -> None:
    markup = HumanApprovalService._reply_markup("opaque-review-id", Platform.TIKTOK)
    approve, reject = markup["inline_keyboard"][0]

    assert approve == {
        "text": "Approve & Publish to TikTok",
        "callback_data": "approve:opaque-review-id",
    }
    assert reject == {
        "text": "Reject",
        "callback_data": "reject:opaque-review-id",
    }
    assert ".mp4" not in json.dumps(markup)
    assert "/" not in approve["callback_data"]


def test_queued_youtube_review_names_the_actual_action() -> None:
    markup = HumanApprovalService._reply_markup(
        "opaque-review-id",
        Platform.YOUTUBE_SHORTS,
        queue_enabled=True,
    )

    assert markup["inline_keyboard"][0][0]["text"] == (
        "Approve & Queue for YouTube"
    )


def test_queued_review_caption_does_not_promise_immediate_publication() -> None:
    caption = HumanApprovalService._build_approval_caption(
        "Hook: test",
        Platform.YOUTUBE_SHORTS,
        queue_enabled=True,
    )

    assert "Approve to queue" in caption
    assert "Approve to publish" not in caption


@pytest.mark.asyncio
async def test_mock_mode_auto_approves_without_network(tmp_path) -> None:
    service = HumanApprovalService(
        settings=Settings(mock_mode=True, render_output_dir=tmp_path, _env_file=None)
    )
    assert await service.send_for_approval(str(_mp4(tmp_path)), "summary") is True
    await service.aclose()


@pytest.mark.asyncio
async def test_send_video_builds_multipart_with_keyboard(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        await request.aread()
        captured.append(request)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = HumanApprovalService(settings=_settings(tmp_path), client=client)

    async def fake_probe(*_args: object, **_kwargs: object) -> MediaFileInfo:
        return MediaFileInfo(
            duration_seconds=30.01,
            width=1080,
            height=1920,
            fps=30,
            video_codec="h264",
            has_audio=True,
        )

    monkeypatch.setattr(telegram_module, "probe_media_file", fake_probe)

    video = _mp4(tmp_path)
    await service._send_approval_video(
        video_path=str(video),
        brief_summary="Hook: test",
        approval_id="abc123",
        expected_sha256=sha256_file(video),
        publish_target=Platform.TIKTOK,
    )
    await service.aclose()

    assert len(captured) == 1
    video_request = captured[0]
    assert video_request.url.path.endswith("/sendVideo")
    assert video_request.headers["content-type"].startswith("multipart/form-data")
    body = video_request.content
    assert b'name="video"' in body
    assert b'name="caption"' in body
    assert b'name="width"' in body and b"1080" in body
    assert b'name="height"' in body and b"1920" in body
    assert b'name="duration"' in body and b"31" in body
    assert b'name="reply_markup"' in body
    assert b"approve:abc123" in body
    assert b"Approve & Publish to TikTok" in body
    assert b"reject:abc123" in body
    assert b"feedback:abc123" in body


@pytest.mark.asyncio
async def test_review_status_edits_video_caption_and_removes_controls(tmp_path) -> None:
    captured: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        await request.aread()
        captured.append(request)
        return httpx.Response(200, json={"ok": True, "result": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = HumanApprovalService(settings=_settings(tmp_path), client=client)
        await service.edit_review_status(77, "Publishing...")

    assert len(captured) == 1
    request = captured[0]
    assert request.url.path.endswith("/editMessageCaption")
    payload = json.loads(request.content)
    assert payload == {
        "chat_id": "-100999",
        "message_id": 77,
        "caption": "Publishing...",
        "reply_markup": {"inline_keyboard": []},
    }


@pytest.mark.asyncio
async def test_review_caption_contains_summary_and_stays_bounded() -> None:
    caption = HumanApprovalService._build_approval_caption("Hook: test")
    assert "Hook: test" in caption
    assert "Approve" in caption
    assert len(caption) <= TELEGRAM_CAPTION_LIMIT


def test_tiktok_publish_keyboard_is_attached_to_video_request() -> None:
    markup = HumanApprovalService._reply_markup("abc123", Platform.TIKTOK)
    keyboard = markup["inline_keyboard"][0]
    assert keyboard[0]["callback_data"] == "approve:abc123"
    assert keyboard[1]["callback_data"] == "reject:abc123"
    metadata_button = markup["inline_keyboard"][1][0]
    assert metadata_button["callback_data"] == "reason:bad_metadata:abc123"
    feedback_button = markup["inline_keyboard"][2][0]
    assert feedback_button["callback_data"] == "feedback:abc123"


def test_review_keyboard_offers_backup_only_when_one_is_available() -> None:
    markup = HumanApprovalService._reply_markup(
        "abc123",
        Platform.YOUTUBE_SHORTS,
        alternate_source_count=2,
    )
    shortcuts = markup["inline_keyboard"][1]

    assert [button["text"] for button in shortcuts] == [
        "Revise metadata",
        "Use backup (2)",
    ]
    assert shortcuts[1]["callback_data"] == "reason:boring_source:abc123"


def test_final_review_round_removes_revision_shortcuts() -> None:
    markup = HumanApprovalService._reply_markup(
        "abc123",
        Platform.YOUTUBE_SHORTS,
        rounds_remaining=0,
        alternate_source_count=2,
    )

    assert len(markup["inline_keyboard"]) == 2
    assert markup["inline_keyboard"][1][0]["callback_data"] == "feedback:abc123"


@pytest.mark.asyncio
async def test_publish_review_delivers_untruncated_details_after_the_video(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[httpx.Request] = []
    waited: dict[str, Any] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        await request.aread()
        captured.append(request)
        return httpx.Response(
            200,
            json={"ok": True, "result": {"message_id": len(captured)}},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = HumanApprovalService(settings=_settings(tmp_path), client=client)

    async def fake_probe(*_args: object, **_kwargs: object) -> MediaFileInfo:
        return MediaFileInfo(
            duration_seconds=30.0,
            width=1080,
            height=1920,
            fps=30,
            video_codec="h264",
            has_audio=True,
        )

    async def fake_wait(
        _approval_id: str,
        *,
        details_message_id: int | None,
        summary_message_id: int | None = None,
        rounds_remaining: int = 1,
    ) -> TelegramReviewOutcome:
        del rounds_remaining
        waited["details_message_id"] = details_message_id
        waited["summary_message_id"] = summary_message_id
        return TelegramReviewOutcome(approved=True)

    monkeypatch.setattr(telegram_module, "probe_media_file", fake_probe)
    monkeypatch.setattr(service, "_wait_for_review", fake_wait)

    video = _mp4(tmp_path)
    brief_summary = "Hook: test\n\nTitle: Alcaraz\nCaption: " + "z" * 1500
    session = await service.send_for_publish_review(
        video_path=str(video),
        brief_summary=brief_summary,
        expected_sha256=sha256_file(video),
        publish_target=Platform.TIKTOK,
    )
    await service.aclose()

    assert session.details_message_id == 1
    assert waited == {"details_message_id": 1, "summary_message_id": 2}
    assert len(captured) == 2
    assert captured[0].url.path.endswith("/sendVideo")

    details_request = captured[1]
    assert details_request.url.path.endswith("/sendMessage")
    payload = json.loads(details_request.content)
    # The reviewer must see the full metadata, not the caption-length preview.
    assert brief_summary in payload["text"]
    assert payload["reply_parameters"] == {"message_id": 1}
    assert "reply_markup" not in payload


@pytest.mark.asyncio
async def test_publish_review_sends_digest_bound_watermark_qa_beside_the_video(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        await request.aread()
        captured.append(request)
        return httpx.Response(
            200,
            json={"ok": True, "result": {"message_id": len(captured)}},
        )

    async def fake_probe(*_args: object, **_kwargs: object) -> MediaFileInfo:
        return MediaFileInfo(
            duration_seconds=30.0,
            width=1080,
            height=1920,
            fps=30,
            video_codec="h264",
            has_audio=True,
        )

    async def fake_wait(*_args: object, **_kwargs: object) -> TelegramReviewOutcome:
        return TelegramReviewOutcome(approved=True)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = HumanApprovalService(settings=_settings(tmp_path), client=client)
    monkeypatch.setattr(telegram_module, "probe_media_file", fake_probe)
    monkeypatch.setattr(service, "_wait_for_review", fake_wait)
    video = _mp4(tmp_path)
    preview = tmp_path / "render.watermark-qa-01.png"
    preview.write_bytes(b"\x89PNG\r\n\x1a\nsynthetic-qa")
    preview.chmod(0o600)

    await service.send_for_publish_review(
        video_path=str(video),
        brief_summary="Hook: test",
        expected_sha256=sha256_file(video),
        publish_target=Platform.TIKTOK,
        qa_preview_paths=(str(preview),),
        qa_preview_sha256=(sha256_file(preview),),
    )
    await service.aclose()

    assert [request.url.path.rsplit("/", 1)[-1] for request in captured] == [
        "sendVideo",
        "sendPhoto",
        "sendMessage",
    ]
    photo = captured[1]
    assert photo.headers["content-type"].startswith("multipart/form-data")
    assert b'name="photo"' in photo.content
    assert b"original, repaired, amplified difference" in photo.content
    assert b'name="reply_to_message_id"' in photo.content
    assert b"1" in photo.content


@pytest.mark.asyncio
async def test_watermark_qa_digest_mismatch_fails_before_telegram_upload(
    tmp_path,
) -> None:
    captured: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"ok": True})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = HumanApprovalService(settings=_settings(tmp_path), client=client)
    video = _mp4(tmp_path)
    preview = tmp_path / "render.watermark-qa-01.png"
    preview.write_bytes(b"\x89PNG\r\n\x1a\nsynthetic-qa")
    preview.chmod(0o600)

    with pytest.raises(ValueError, match="changed"):
        await service.send_for_publish_review(
            video_path=str(video),
            brief_summary="Hook: test",
            expected_sha256=sha256_file(video),
            qa_preview_paths=(str(preview),),
            qa_preview_sha256=("0" * 64,),
        )
    await service.aclose()

    assert captured == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filename", "mode", "message"),
    [
        ("unrelated.png", 0o600, "must be a PNG beside the render"),
        ("render.watermark-qa-01.png", 0o644, "must be owner-only"),
    ],
)
async def test_watermark_qa_preview_must_be_private_and_pipeline_named(
    tmp_path,
    filename: str,
    mode: int,
    message: str,
) -> None:
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, json={"ok": True})
        )
    )
    service = HumanApprovalService(settings=_settings(tmp_path), client=client)
    video = _mp4(tmp_path)
    preview = tmp_path / filename
    preview.write_bytes(b"\x89PNG\r\n\x1a\nsynthetic-qa")
    preview.chmod(mode)

    with pytest.raises(ValueError, match=message):
        await service.send_for_publish_review(
            video_path=str(video),
            brief_summary="Hook: test",
            expected_sha256=sha256_file(video),
            qa_preview_paths=(str(preview),),
            qa_preview_sha256=(sha256_file(preview),),
        )
    await service.aclose()


@pytest.mark.asyncio
async def test_oversize_details_fail_closed_before_uploading_the_video(
    tmp_path,
) -> None:
    captured: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        await request.aread()
        captured.append(request)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = HumanApprovalService(settings=_settings(tmp_path), client=client)

    video = _mp4(tmp_path)
    with pytest.raises(ValueError, match="message limit"):
        await service.send_for_publish_review(
            video_path=str(video),
            brief_summary="x" * 5000,
            expected_sha256=sha256_file(video),
            publish_target=Platform.TIKTOK,
        )
    await service.aclose()

    assert captured == []


@pytest.mark.parametrize("status_code", [401, 403])
def test_revoked_credentials_raise_a_distinct_error_without_the_token(
    status_code: int,
) -> None:
    response = httpx.Response(
        status_code,
        request=httpx.Request("POST", "https://api.telegram.org/bot123:secret/getUpdates"),
    )

    with pytest.raises(TelegramAuthError) as failure:
        _raise_for_telegram_status(response)

    assert failure.value.status_code == status_code
    assert isinstance(failure.value, RuntimeError)
    assert "secret" not in str(failure.value)


def test_other_client_errors_stay_generic_runtime_errors() -> None:
    response = httpx.Response(404, request=httpx.Request("POST", "https://example.test/"))

    with pytest.raises(RuntimeError) as failure:
        _raise_for_telegram_status(response)

    assert not isinstance(failure.value, TelegramAuthError)


@pytest.mark.asyncio
async def test_failed_details_message_retracts_the_live_approval_keyboard(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        await request.aread()
        captured.append(request)
        if request.url.path.endswith("/sendMessage"):
            return httpx.Response(400, json={"ok": False, "description": "rejected"})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 11}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = HumanApprovalService(settings=_settings(tmp_path), client=client)

    async def fake_probe(*_args: object, **_kwargs: object) -> MediaFileInfo:
        return MediaFileInfo(
            duration_seconds=30.0,
            width=1080,
            height=1920,
            fps=30,
            video_codec="h264",
            has_audio=True,
        )

    monkeypatch.setattr(telegram_module, "probe_media_file", fake_probe)

    video = _mp4(tmp_path)
    with pytest.raises(RuntimeError):
        await service.send_for_publish_review(
            video_path=str(video),
            brief_summary="Hook: test",
            expected_sha256=sha256_file(video),
            publish_target=Platform.TIKTOK,
        )
    await service.aclose()

    paths = [request.url.path for request in captured]
    assert paths[0].endswith("/sendVideo")
    assert paths[-1].endswith("/editMessageReplyMarkup")
    cleanup = json.loads(captured[-1].content)
    assert cleanup == {
        "chat_id": "-100999",
        "message_id": 11,
        "reply_markup": {"inline_keyboard": []},
    }


@pytest.mark.asyncio
async def test_timed_out_review_retracts_the_old_approval_keyboard(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = HumanApprovalService(settings=_settings(tmp_path))
    video = _mp4(tmp_path)
    discarded: list[int] = []

    async def fake_send_video(**_kwargs: object) -> dict[str, Any]:
        return {"message_id": 11}

    async def fake_send_text(*_args: object, **_kwargs: object) -> dict[str, Any]:
        return {"message_id": 12}

    async def fake_wait(*_args: object, **_kwargs: object) -> TelegramReviewOutcome:
        raise TimeoutError("review expired")

    async def fake_discard(message_id: int) -> None:
        discarded.append(message_id)

    monkeypatch.setattr(service, "_send_approval_video", fake_send_video)
    monkeypatch.setattr(service, "_send_text", fake_send_text)
    monkeypatch.setattr(service, "_wait_for_review", fake_wait)
    monkeypatch.setattr(service, "_discard_review_keyboard", fake_discard)

    with pytest.raises(TimeoutError, match="expired"):
        await service.send_for_publish_review(
            video_path=str(video),
            brief_summary="Hook: test",
            expected_sha256=sha256_file(video),
            publish_target=Platform.YOUTUBE_SHORTS,
        )
    await service.aclose()

    assert discarded == [11]


def test_queue_action_summary_names_window_and_timezone(tmp_path) -> None:
    service = HumanApprovalService(
        settings=_settings(
            tmp_path,
            candidate_queue_enabled=True,
            scheduler_posting_window_enabled=True,
            scheduler_posting_window_start="09:30",
            scheduler_posting_window_end="11:00",
            scheduler_timezone="America/Toronto",
        )
    )

    summary = service._publication_action_summary(Platform.YOUTUBE_SHORTS)

    assert summary == (
        "Approval action: queue for YouTube; publish during the next "
        "09:30-11:00 America/Toronto posting window."
    )


@pytest.mark.asyncio
async def test_reply_to_the_details_message_is_recorded_as_feedback(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    updates: list[dict[str, Any]] = [
        {
            "update_id": 1,
            "message": {
                "message_id": 30,
                "chat": {"id": -100999},
                "from": {"id": 42},
                "text": "The video is squished.",
                "reply_to_message": {"message_id": 21},
            },
        },
        {
            "update_id": 2,
            "callback_query": {
                "id": "callback-reject",
                "data": "reject:approval-1",
                "from": {"id": 42},
                "message": {"message_id": 20, "chat": {"id": -100999}},
            },
        },
        # Reject now opens the reason list, so the decision needs a second press.
        {
            "update_id": 3,
            "callback_query": {
                "id": "callback-reason",
                "data": "reason:other:approval-1",
                "from": {"id": 42},
                "message": {"message_id": 20, "chat": {"id": -100999}},
            },
        },
    ]

    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: None))
    service = HumanApprovalService(settings=_settings(tmp_path), client=client)

    async def get_updates(*, offset: int | None, timeout: int) -> list[dict[str, Any]]:
        del offset, timeout
        return [updates.pop(0)]

    async def noop(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(service, "_get_updates", get_updates)
    monkeypatch.setattr(service, "_answer_callback_query", noop)
    monkeypatch.setattr(service, "_send_feedback_acknowledgement", noop)
    monkeypatch.setattr(service, "_clear_inline_keyboard", noop)
    monkeypatch.setattr(service, "_replace_inline_keyboard", noop)

    outcome = await service._wait_for_review(
        "approval-1",
        details_message_id=20,
        summary_message_id=21,
    )
    await service.aclose()

    assert outcome.approved is False
    assert outcome.feedback_text == "The video is squished."


@pytest.mark.asyncio
async def test_oversize_render_fails_closed(tmp_path) -> None:
    captured: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        await request.aread()
        captured.append(request)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = HumanApprovalService(
        settings=_settings(tmp_path, telegram_max_video_bytes=1024),
        client=client,
    )

    video = _mp4(tmp_path, size=4096)
    with pytest.raises(ValueError, match="too large"):
        await service._send_approval_video(
            video_path=str(video),
            brief_summary="Hook: test",
            approval_id="abc123",
            expected_sha256=sha256_file(video),
        )
    await service.aclose()

    assert captured == []


@pytest.mark.asyncio
async def test_a_transient_timeout_does_not_burn_the_rendered_video(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every other outbound Telegram call is retried; sendVideo was not.

    One ReadTimeout ended the cycle with exit 21, and because the publish
    ledger holds UNIQUE (source_platform, source_key, destination_platform)
    the source could never be attempted again - a network blip permanently
    burned it. Two candidates were lost that way on 2026-08-12. This is the
    most expensive call the pipeline makes and was the only one unprotected.
    """

    attempts: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        await request.aread()
        attempts.append(request)
        if len(attempts) == 1:
            raise httpx.ReadTimeout("simulated transport blip")
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 7}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = HumanApprovalService(settings=_settings(tmp_path), client=client)

    async def fake_probe(*_args: object, **_kwargs: object) -> MediaFileInfo:
        return MediaFileInfo(
            duration_seconds=30.0,
            width=1080,
            height=1920,
            fps=30,
            video_codec="h264",
            has_audio=True,
        )

    monkeypatch.setattr(telegram_module, "probe_media_file", fake_probe)

    video = _mp4(tmp_path)
    result = await service._send_approval_video(
        video_path=str(video),
        brief_summary="Hook: test",
        approval_id="abc123",
        expected_sha256=sha256_file(video),
        publish_target=Platform.TIKTOK,
    )
    await service.aclose()

    assert len(attempts) == 2, "the blip should have been retried, not fatal"
    assert result["message_id"] == 7
    # The file must be re-read on the retry, not sent as an exhausted handle.
    assert b'name="video"' in attempts[1].content


def test_caption_tells_the_reviewer_reject_asks_why_when_rounds_remain() -> None:
    """The copy has to describe the two-step Reject, or nobody taps a reason."""

    caption = HumanApprovalService._build_approval_caption(
        "Hook: test", rounds_remaining=2
    )
    assert "discard" not in caption.casefold()
    assert "reason" in caption.casefold()


def test_caption_still_says_discard_when_no_revision_rounds_remain() -> None:
    """At zero rounds Reject really is terminal, so 'discard' is the truth."""

    caption = HumanApprovalService._build_approval_caption(
        "Hook: test", rounds_remaining=0
    )
    assert "discard" in caption.casefold()


def test_approval_details_name_the_reason_step_when_rounds_remain() -> None:
    text = HumanApprovalService._build_approval_text("Hook: test", rounds_remaining=1)
    assert "reason" in text.casefold()
