"""Security tests for Telegram approval handling."""

from __future__ import annotations

import json

import httpx
import pytest

from config import Settings
from services.telegram import (
    HumanApprovalService,
    RetryableTelegramError,
    send_operational_alert,
)


def _alert_settings(**overrides) -> Settings:
    params = dict(
        mock_mode=False,
        mock_telegram=False,
        mock_publisher=True,
        telegram_bot_token="123:secret",
        telegram_chat_id="-100999",
        telegram_allowed_user_ids={42},
        _env_file=None,
    )
    params.update(overrides)
    return Settings(**params)


def test_callback_requires_expected_chat_and_user() -> None:
    service = HumanApprovalService(
        settings=Settings(
            mock_mode=True,
            telegram_chat_id="-100123",
            telegram_allowed_user_ids={42},
            _env_file=None,
        )
    )

    assert service._callback_is_authorized(
        {
            "from": {"id": 42},
            "message": {"chat": {"id": -100123}},
        }
    )
    assert not service._callback_is_authorized(
        {
            "from": {"id": 99},
            "message": {"chat": {"id": -100123}},
        }
    )
    assert not service._callback_is_authorized(
        {
            "from": {"id": 42},
            "message": {"chat": {"id": -100999}},
        }
    )


def test_retryable_telegram_error_does_not_include_token() -> None:
    error = RetryableTelegramError(429, "retryable Telegram HTTP status 429")

    assert "123456:secret" not in str(error)


@pytest.mark.asyncio
async def test_operational_alert_noops_in_mock_mode() -> None:
    # use_mock_telegram derives from mock_mode; a mock alert must never touch
    # the network, so no client is required.
    await send_operational_alert(
        "scheduler skipped a cycle",
        settings=Settings(mock_mode=True, _env_file=None),
    )


@pytest.mark.asyncio
async def test_operational_alert_posts_sendmessage() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["payload"] = json.loads(request.content)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 7}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        await send_operational_alert(
            "boom", kind="error", settings=_alert_settings(), client=client
        )
    finally:
        await client.aclose()

    assert captured["url"].endswith("/bot123:secret/sendMessage")
    # Raw operational prose now gets the same human-readable update template.
    assert captured["payload"] == {
        "chat_id": "-100999",
        "text": (
            "<b>[ERROR] Pipeline error</b>\n"
            "<b>Problem:</b> boom"
        ),
        "parse_mode": "HTML",
    }


@pytest.mark.asyncio
async def test_operational_alert_redacts_transport_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connect failed for https://api.telegram.org/bot123:secret")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(RetryableTelegramError) as excinfo:
            await send_operational_alert(
                "hi", settings=_alert_settings(), client=client
            )
    finally:
        await client.aclose()

    assert "123:secret" not in str(excinfo.value)
    assert "ConnectError" in str(excinfo.value)


@pytest.mark.asyncio
async def test_operational_alert_raises_when_not_ok() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": False, "description": "chat not found"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(ValueError):
            await send_operational_alert(
                "hi", settings=_alert_settings(), client=client
            )
    finally:
        await client.aclose()
