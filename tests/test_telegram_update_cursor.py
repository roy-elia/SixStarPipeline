"""The approval flow and the feedback worker share one Telegram update cursor.

Telegram's getUpdates delivers each update exactly once: passing an offset
permanently acknowledges everything below it. Two consumers over one bot token
therefore cannot keep private cursors without destroying each other's view of
the stream. These tests pin the contract that keeps them coherent.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from config import Settings
from services.telegram import HumanApprovalService
from services.telegram_review_registry import TelegramReviewRegistry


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
        telegram_review_registry_path=tmp_path / "telegram_reviews.sqlite",
        _env_file=None,
    )


def _approve(update_id: int) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "callback_query": {
            "id": "callback-approve",
            "data": "approve:approval-1",
            "from": {"id": 123456789},
            "message": {"message_id": 10, "chat": {"id": 123456789}},
        },
    }


async def _run_review(
    service: HumanApprovalService,
    monkeypatch: pytest.MonkeyPatch,
    updates: list[dict[str, Any]],
) -> list[int | None]:
    """Drive one review to a terminal press, recording the offsets requested."""

    seen_offsets: list[int | None] = []
    queue = list(updates)

    async def get_updates(*, offset: int | None, timeout: int) -> list[dict[str, Any]]:
        del timeout
        seen_offsets.append(offset)
        return [queue.pop(0)] if queue else []

    async def noop(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(service, "_get_updates", get_updates)
    monkeypatch.setattr(service, "_answer_callback_query", noop)
    monkeypatch.setattr(service, "_clear_inline_keyboard", noop)
    monkeypatch.setattr(service, "_replace_inline_keyboard", noop)
    await service._wait_for_review("approval-1", details_message_id=10)
    return seen_offsets


@pytest.mark.asyncio
async def test_approval_wait_resumes_from_the_shared_cursor(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    registry = TelegramReviewRegistry.from_settings(settings)
    registry.advance_cursor(500)
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: None))
    service = HumanApprovalService(settings=settings, client=client)

    try:
        offsets = await _run_review(service, monkeypatch, [_approve(500)])
    finally:
        await service.aclose()

    # Starting at None asks Telegram for the whole unacknowledged backlog and
    # acknowledges it, silently destroying feedback the worker had not read.
    assert offsets[0] == 500


@pytest.mark.asyncio
async def test_approval_wait_persists_what_it_acknowledged(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    registry = TelegramReviewRegistry.from_settings(settings)
    registry.advance_cursor(500)
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: None))
    service = HumanApprovalService(settings=settings, client=client)

    try:
        await _run_review(service, monkeypatch, [_approve(500)])
    finally:
        await service.aclose()

    # Telegram will not redeliver update 500, so a cursor left at 500 points the
    # feedback worker at a gap it can never fill.
    assert TelegramReviewRegistry.from_settings(settings).cursor() == 501


@pytest.mark.asyncio
async def test_approval_wait_never_rewinds_the_shared_cursor(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    registry = TelegramReviewRegistry.from_settings(settings)
    registry.advance_cursor(900)
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: None))
    service = HumanApprovalService(settings=settings, client=client)

    # A late update carrying a lower id must not drag the shared cursor back and
    # replay everything the feedback worker already handled.
    try:
        await _run_review(service, monkeypatch, [_approve(400)])
    finally:
        await service.aclose()

    assert TelegramReviewRegistry.from_settings(settings).cursor() == 900
