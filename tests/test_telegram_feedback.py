"""Hermetic Telegram conversation tests for the phone feedback loop."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from config import Settings
from services.reviewer_feedback import FeedbackCategory
from services.telegram import REJECT_REASONS, HumanApprovalService


def _settings(tmp_path) -> Settings:
    return Settings(
        mock_mode=False,
        mock_telegram=False,
        mock_publisher=True,
        telegram_bot_token="123:secret",
        telegram_chat_id="123456789",
        telegram_allowed_user_ids={123456789},
        telegram_approval_timeout_seconds=5,
        telegram_poll_lock_path=tmp_path / "poll.lock",
        # The approval wait now rides the shared update cursor, so an
        # unset path here would read and write the production registry.
        telegram_review_registry_path=tmp_path / "telegram_reviews.sqlite",
        _env_file=None,
    )


def _callback(action: str, *, user_id: int = 123456789) -> dict[str, Any]:
    return {
        "callback_query": {
            "id": f"callback-{action}",
            "data": f"{action}:approval-1",
            "from": {"id": user_id},
            "message": {
                "message_id": 10,
                "chat": {"id": 123456789},
            },
        }
    }


def _reply(
    text: str,
    *,
    reply_to: int = 11,
    user_id: int = 123456789,
) -> dict[str, Any]:
    return {
        "message": {
            "message_id": 20,
            "chat": {"id": 123456789},
            "from": {"id": user_id},
            "text": text,
            "reply_to_message": {"message_id": reply_to},
        }
    }


async def _service_with_updates(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    updates: list[dict[str, Any]],
) -> tuple[HumanApprovalService, list[str]]:
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: None))
    service = HumanApprovalService(settings=_settings(tmp_path), client=client)
    queue = list(updates)
    answers: list[str] = []

    async def get_updates(*, offset: int | None, timeout: int) -> list[dict[str, Any]]:
        del offset, timeout
        update = queue.pop(0)
        update["update_id"] = len(updates) - len(queue)
        return [update]

    async def answer(*, callback_query_id: str, text: str) -> None:
        del callback_query_id
        answers.append(text)

    async def prompt(_details_message_id: int | None) -> int:
        return 11

    async def noop(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(service, "_get_updates", get_updates)
    monkeypatch.setattr(service, "_answer_callback_query", answer)
    monkeypatch.setattr(service, "_send_feedback_prompt", prompt)
    monkeypatch.setattr(service, "_send_feedback_acknowledgement", noop)
    monkeypatch.setattr(service, "_clear_inline_keyboard", noop)
    return service, answers


@pytest.mark.asyncio
async def test_feedback_reply_then_reject_returns_typed_review(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, answers = await _service_with_updates(
        tmp_path,
        monkeypatch,
        [
            _callback("feedback"),
            _reply("The video is squished and text covers the shots."),
            _callback("reject"),
            _callback("reason:other"),
        ],
    )

    async def noop(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(service, "_replace_inline_keyboard", noop)
    try:
        outcome = await service._wait_for_review(
            "approval-1",
            details_message_id=10,
        )
    finally:
        await service.aclose()

    assert outcome.approved is False
    assert outcome.feedback_text == "The video is squished and text covers the shots."
    assert outcome.categories == [
        FeedbackCategory.SQUISHED_VIDEO,
        FeedbackCategory.TEXT_OBSTRUCTS_ACTION,
    ]
    # Reject now asks why before it commits, so the reviewer is prompted twice.
    assert answers == ["Reply with your feedback", "Why?", "Rejected"]


@pytest.mark.asyncio
async def test_reject_without_feedback_still_ends_the_review(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Silence is a complete rejection; the reason list does not demand prose."""

    service, answers = await _service_with_updates(
        tmp_path,
        monkeypatch,
        [
            _callback("reject"),
            _callback("reason:other"),
        ],
    )

    async def noop(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(service, "_replace_inline_keyboard", noop)
    try:
        outcome = await service._wait_for_review(
            "approval-1",
            details_message_id=10,
        )
    finally:
        await service.aclose()

    assert outcome.approved is False
    assert outcome.feedback_text is None
    assert outcome.categories == []
    assert outcome.reason is FeedbackCategory.OTHER
    assert answers == ["Why?", "Rejected"]


@pytest.mark.asyncio
async def test_unscoped_and_unauthorized_text_cannot_be_learned_or_decide(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, _answers = await _service_with_updates(
        tmp_path,
        monkeypatch,
        [
            _reply("bad crop", reply_to=999),
            _reply("squished", user_id=99),
            _callback("approve"),
        ],
    )
    try:
        outcome = await service._wait_for_review(
            "approval-1",
            details_message_id=10,
        )
    finally:
        await service.aclose()

    assert outcome.approved is True
    assert outcome.feedback_text is None
    assert outcome.categories == []


@pytest.mark.asyncio
async def test_feedback_text_alone_never_approves_publication(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, answers = await _service_with_updates(
        tmp_path,
        monkeypatch,
        [
            _reply("The title is bad", reply_to=10),
            _callback("approve"),
        ],
    )
    try:
        outcome = await service._wait_for_review(
            "approval-1",
            details_message_id=10,
        )
    finally:
        await service.aclose()

    assert outcome.approved is True
    assert outcome.categories == [FeedbackCategory.BAD_METADATA]
    assert answers == ["Approved"]


@pytest.mark.asyncio
async def test_expired_callback_acknowledgement_does_not_discard_decision(
    tmp_path,
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"ok": False})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = HumanApprovalService(settings=_settings(tmp_path), client=client)
        await service._answer_callback_query("expired-query", "Approved")
        await service._clear_inline_keyboard(
            {"message_id": 10, "chat": {"id": 123456789}}
        )


def test_reject_reasons_cover_only_what_the_pipeline_can_repair() -> None:
    """A button that files a reason nothing repairs reads as a promise."""

    assert REJECT_REASONS == (
        (FeedbackCategory.BAD_METADATA, "Bad title/caption"),
        (FeedbackCategory.WEAK_HOOK, "Weak hook"),
        (FeedbackCategory.TOO_LONG, "Too long"),
        (FeedbackCategory.SOURCE_WATERMARK, "Watermark visible"),
        (FeedbackCategory.WEAK_MOMENT, "Wrong moment"),
        (FeedbackCategory.BORING_SOURCE, "Wrong clip"),
        (FeedbackCategory.OTHER, "Other"),
    )


def test_every_offered_reason_has_a_repair_behind_it() -> None:
    """The buttons and the router must not drift apart.

    "Other" is the deliberate exception: it stores the note and ends the run,
    which is what it says on the button.
    """

    from models import CreativeBrief, SourceVideoAsset, VideoEditClip
    from models import Platform as _Platform
    from services.brief_revision import plan_revision

    brief = CreativeBrief(
        source=SourceVideoAsset(
            platform=_Platform.YOUTUBE_SHORTS,
            origin_account="example_creator_i",
            video_url="https://cdn.example.com/source.mp4",
            view_count=1,
            comment_count=1,
            save_count=1,
            audio_id="sound-1",
            raw_transcript="Alcaraz rips a return winner.",
        ),
        hook_text="Alcaraz return winner",
        clips=[VideoEditClip(start_time=0, end_time=40)],
        fact_checks=[],
    )

    for category, label in REJECT_REASONS:
        route = plan_revision(brief, category, feedback=None).route
        if category is FeedbackCategory.OTHER:
            assert route == "end", label
        else:
            assert route in {"optimize", "render", "strategy"}, label


def test_the_reason_keyboard_is_keyed_by_the_same_approval_id() -> None:
    markup = HumanApprovalService._reason_markup("approval-1")

    buttons = [button for row in markup["inline_keyboard"] for button in row]
    assert [button["callback_data"] for button in buttons] == [
        "reason:bad_metadata:approval-1",
        "reason:weak_hook:approval-1",
        "reason:too_long:approval-1",
        "reason:source_watermark:approval-1",
        "reason:weak_moment:approval-1",
        "reason:boring_source:approval-1",
        "reason:other:approval-1",
    ]


def test_the_reason_keyboard_is_withheld_when_no_rounds_remain() -> None:
    """Asking why, when nothing can be done about the answer, is a false promise."""

    assert HumanApprovalService._reason_markup("approval-1", rounds_remaining=0) is None


@pytest.mark.asyncio
async def test_reject_asks_for_a_reason_before_it_terminates(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject alone is no longer a decision; the reason completes it."""

    service, _answers = await _service_with_updates(
        tmp_path,
        monkeypatch,
        [_callback("reject"), _callback("reason:too_long")],
    )

    async def noop(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(service, "_replace_inline_keyboard", noop)
    try:
        outcome = await service._wait_for_review(
            "approval-1",
            details_message_id=10,
        )
    finally:
        await service.aclose()

    assert outcome.approved is False
    assert outcome.reason is FeedbackCategory.TOO_LONG


@pytest.mark.asyncio
async def test_the_reason_button_outranks_the_classifier(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reviewer knows why they rejected; their prose is only a hint.

    The text here classifies as a watermark complaint. The button says the edit
    ran long. A repair driven by the text would inpaint a mark nobody minded and
    leave the length alone.
    """

    service, _answers = await _service_with_updates(
        tmp_path,
        monkeypatch,
        [
            _callback("feedback"),
            _reply("the watermark is all over this"),
            _callback("reject"),
            _callback("reason:too_long"),
        ],
    )

    async def noop(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(service, "_replace_inline_keyboard", noop)
    try:
        outcome = await service._wait_for_review(
            "approval-1",
            details_message_id=10,
        )
    finally:
        await service.aclose()

    assert outcome.reason is FeedbackCategory.TOO_LONG
    assert outcome.feedback_text == "the watermark is all over this"
    assert FeedbackCategory.SOURCE_WATERMARK in outcome.categories


@pytest.mark.asyncio
async def test_reject_stays_terminal_when_no_rounds_remain(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With nothing left to spend, Reject is the single press it always was."""

    service, _answers = await _service_with_updates(
        tmp_path,
        monkeypatch,
        [_callback("reject")],
    )
    try:
        outcome = await service._wait_for_review(
            "approval-1",
            details_message_id=10,
            rounds_remaining=0,
        )
    finally:
        await service.aclose()

    assert outcome.approved is False
    assert outcome.reason is None


@pytest.mark.asyncio
async def test_reject_without_a_reason_survives_the_timeout(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tapped Reject outlives a missing reason instead of dying as a timeout.

    Losing it costs the reviewer an hour of silence and records no decision at
    all, which is exactly how every production rejection went missing once
    Reject stopped being a single press.
    """

    import services.telegram as telegram_module

    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: None))
    service = HumanApprovalService(settings=_settings(tmp_path), client=client)
    queue = [_callback("reject")]
    exhausted = {"value": False}

    async def get_updates(*, offset: int | None, timeout: int) -> list[dict[str, Any]]:
        del offset, timeout
        if queue:
            update = queue.pop(0)
            update["update_id"] = 1
            return [update]
        exhausted["value"] = True
        return []

    async def noop(*_args: object, **_kwargs: object) -> None:
        return None

    async def answer(*, callback_query_id: str, text: str) -> None:
        del callback_query_id, text

    monkeypatch.setattr(service, "_get_updates", get_updates)
    monkeypatch.setattr(service, "_answer_callback_query", answer)
    monkeypatch.setattr(service, "_replace_inline_keyboard", noop)
    monkeypatch.setattr(service, "_clear_inline_keyboard", noop)
    monkeypatch.setattr(service, "_finalize_review_message", noop)
    monkeypatch.setattr(
        telegram_module.time,
        "monotonic",
        lambda: 10_000.0 if exhausted["value"] else 0.0,
    )

    try:
        outcome = await service._wait_for_review(
            "approval-1",
            details_message_id=10,
        )
    finally:
        await service.aclose()

    assert outcome.approved is False
    assert outcome.reason is None
