"""Tests that Telegram credentials stay redacted but reach the wire intact."""

from __future__ import annotations

import httpx
import pytest
from pydantic import SecretStr

from config import Settings
from services.telegram import HumanApprovalService, send_operational_alert


def _settings(**overrides: object) -> Settings:
    params: dict[str, object] = {
        "mock_mode": False,
        "mock_telegram": False,
        "mock_publisher": True,
        "telegram_bot_token": "123:secret",
        "telegram_chat_id": "-100999",
        "telegram_allowed_user_ids": {42},
        "_env_file": None,
    }
    params.update(overrides)
    return Settings(**params)


def test_bot_token_is_redacted_in_settings_but_plain_in_the_method_url() -> None:
    """The token must never render itself, yet the URL path needs its real value.

    ``f"{SecretStr(...)}"`` yields asterisks, so interpolating the field directly
    would build a URL Telegram cannot route while looking correct in review.
    """

    settings = _settings()

    assert "123:secret" not in repr(settings)
    assert str(settings.telegram_bot_token) == "**********"

    service = HumanApprovalService(settings=settings)
    url = service._telegram_method_url("sendMessage")

    assert url.endswith("/bot123:secret/sendMessage")
    assert "*" not in url


def test_blank_credentials_fail_closed_despite_truthy_secretstr() -> None:
    """Whitespace-only credentials are truthy, so the guards must test emptiness.

    Settings normalizes a blank credential to None, so ``model_copy`` is what
    puts the blank SecretStr in place that a truthiness test would accept.
    """

    blank = _settings().model_copy(
        update={
            "telegram_bot_token": SecretStr("   "),
            "telegram_chat_id": SecretStr(""),
        }
    )

    # The trap this guards against: a credential that holds nothing usable but
    # still passes `if not token`.
    assert bool(blank.telegram_bot_token) is True

    service = HumanApprovalService(settings=blank)
    with pytest.raises(ValueError, match="TELEGRAM_BOT_TOKEN"):
        service._telegram_method_url("sendMessage")
    with pytest.raises(ValueError, match="TELEGRAM_CHAT_ID"):
        service._require_chat_id()


def test_settings_normalize_blank_credentials_to_none() -> None:
    """The boundary drops blanks so no gate downstream ever sees an empty secret."""

    settings = _settings(telegram_bot_token="   ", telegram_chat_id="")

    assert settings.telegram_bot_token is None
    assert settings.telegram_chat_id is None


@pytest.mark.asyncio
async def test_operational_alert_sends_unwrapped_token_and_chat_id() -> None:
    """The alert path builds its own URL and JSON body outside the service."""

    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = request.read().decode("utf-8")
        return httpx.Response(200, json={"ok": True})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        await send_operational_alert(
            "scheduler stalled",
            settings=_settings(),
            client=client,
        )
    finally:
        await client.aclose()

    assert seen["path"] == "/bot123:secret/sendMessage"
    assert '"chat_id":"-100999"' in str(seen["body"])
    assert "*" not in str(seen["body"])


@pytest.mark.asyncio
async def test_operational_alert_rejects_blank_credentials() -> None:
    blank = _settings().model_copy(update={"telegram_chat_id": SecretStr("")})

    with pytest.raises(ValueError, match="TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID"):
        await send_operational_alert("scheduler stalled", settings=blank)
