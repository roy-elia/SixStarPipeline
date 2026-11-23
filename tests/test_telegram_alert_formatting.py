"""Tests that formatted alerts reach Telegram and survive a formatting fault."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

import services.telegram as telegram_module
from config import Settings
from services.telegram import (
    send_event_alert,
    send_grouped_event_alert,
    send_operational_alert,
)
from services.telegram_format import NotificationEvent, Severity, event_from_kind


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


def _event() -> NotificationEvent:
    return NotificationEvent(
        title="Publish failed",
        severity=Severity.FAILURE,
        reason="YouTube quota exceeded",
        video_id="a1b2c3",
    )


def test_error_kind_maps_to_a_failure_the_operator_can_spot() -> None:
    event = event_from_kind("error", "the queue ledger retained the result")

    assert event.severity is Severity.FAILURE
    assert event.reason == "the queue ledger retained the result"


def test_known_failure_kind_supplies_impact_and_next_step() -> None:
    event = event_from_kind("render_failed", "Remotion timed out")

    assert event.impact == "No video was sent for approval."
    assert "next scheduled cycle" in (event.next_step or "")


def test_a_routine_skip_is_not_dressed_up_as_a_failure() -> None:
    """Every cycle outside the posting window would otherwise cry wolf."""

    assert event_from_kind("posting_window_closed", "outside window").severity is (
        Severity.INFO
    )


def test_an_unrecognized_kind_still_produces_a_readable_title() -> None:
    """New producers must not have to register here before they can alert."""

    event = event_from_kind("weird_new_thing", "something happened")

    assert event.severity is Severity.INFO
    assert event.title == "Weird new thing"
    assert event.reason == "something happened"


@pytest.mark.asyncio
async def test_an_event_alert_is_sent_as_html() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["payload"] = json.loads(request.content)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 7}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        await send_event_alert(_event(), settings=_settings(), client=client)
    finally:
        await client.aclose()

    payload = captured["payload"]
    assert payload["parse_mode"] == "HTML"
    assert "<b>[ERROR] Publish failed</b>" in payload["text"]
    assert "YouTube quota exceeded" in payload["text"]


@pytest.mark.asyncio
async def test_a_rejected_entity_resends_the_alert_as_plain_text() -> None:
    """A formatting bug must never be able to swallow an operational alert.

    Telegram answers a malformed entity with 400 'can't parse entities'. The
    alert is the operator's only signal that the pipeline broke, so it goes out
    again stripped of markup rather than being dropped.
    """

    attempts: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        attempts.append(payload)
        if payload.get("parse_mode") == "HTML":
            return httpx.Response(
                400,
                json={
                    "ok": False,
                    "description": "Bad Request: can't parse entities: oops",
                },
            )
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 7}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        await send_event_alert(_event(), settings=_settings(), client=client)
    finally:
        await client.aclose()

    assert len(attempts) == 2
    assert "parse_mode" not in attempts[1]
    assert "<b>" not in str(attempts[1]["text"])
    assert "Publish failed" in str(attempts[1]["text"])
    assert "YouTube quota exceeded" in str(attempts[1]["text"])


@pytest.mark.asyncio
async def test_a_400_that_is_not_a_parse_error_is_not_retried_blindly() -> None:
    """Only a formatting fault is recoverable by resending; the rest must surface."""

    attempts: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(json.loads(request.content))
        return httpx.Response(
            400, json={"ok": False, "description": "Bad Request: chat not found"}
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises((RuntimeError, ValueError)):
            await send_event_alert(_event(), settings=_settings(), client=client)
    finally:
        await client.aclose()

    assert len(attempts) == 1


@pytest.mark.asyncio
async def test_a_plain_string_alert_is_escaped_rather_than_trusted() -> None:
    """Legacy callers pass raw prose; an angle bracket in it must not break HTML."""

    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["payload"] = json.loads(request.content)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 7}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        await send_operational_alert(
            "exit code <1> & rising", settings=_settings(), client=client
        )
    finally:
        await client.aclose()

    assert "&lt;1&gt;" in str(captured["payload"]["text"])
    assert "&amp;" in str(captured["payload"]["text"])


@pytest.mark.asyncio
async def test_event_alerts_stay_off_the_network_in_mock_mode() -> None:
    await send_event_alert(_event(), settings=Settings(mock_mode=True, _env_file=None))


@pytest.mark.asyncio
async def test_identical_operational_alerts_edit_one_message_in_the_window(
    tmp_path,
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={"ok": True, "result": {"message_id": 7}},
        )

    settings = _settings(
        telegram_notification_state_path=tmp_path / "notifications.sqlite",
        telegram_notification_group_window_seconds=3600,
    )
    now = datetime(2026, 9, 7, 17, 0, tzinfo=timezone.utc)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await send_grouped_event_alert(
            _event(), settings=settings, client=client, now=now
        )
        await send_grouped_event_alert(
            _event(),
            settings=settings,
            client=client,
            now=now + timedelta(minutes=5),
        )

    assert [request.url.path.rsplit("/", 1)[-1] for request in requests] == [
        "sendMessage",
        "editMessageText",
    ]
    grouped = json.loads(requests[1].content)
    assert grouped["message_id"] == 7
    assert "Seen 2 times in this window" in grouped["text"]
    assert grouped["text"].count("YouTube quota exceeded") == 1


@pytest.mark.asyncio
async def test_grouping_window_expiry_sends_a_fresh_message(tmp_path) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={"ok": True, "result": {"message_id": len(requests)}},
        )

    settings = _settings(
        telegram_notification_state_path=tmp_path / "notifications.sqlite",
        telegram_notification_group_window_seconds=3600,
    )
    now = datetime(2026, 9, 7, 17, 0, tzinfo=timezone.utc)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await send_grouped_event_alert(
            _event(), settings=settings, client=client, now=now
        )
        await send_grouped_event_alert(
            _event(),
            settings=settings,
            client=client,
            now=now + timedelta(minutes=55),
        )
        await send_grouped_event_alert(
            _event(),
            settings=settings,
            client=client,
            now=now + timedelta(hours=1, seconds=1),
        )

    assert [request.url.path.rsplit("/", 1)[-1] for request in requests] == [
        "sendMessage",
        "editMessageText",
        "sendMessage",
    ]


@pytest.mark.asyncio
async def test_failed_first_send_is_not_remembered_as_delivered(tmp_path) -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ConnectError("offline")
        return httpx.Response(
            200,
            json={"ok": True, "result": {"message_id": 9}},
        )

    settings = _settings(
        telegram_notification_state_path=tmp_path / "notifications.sqlite",
    )
    now = datetime(2026, 9, 7, 17, 0, tzinfo=timezone.utc)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(Exception):
            await send_grouped_event_alert(
                _event(), settings=settings, client=client, now=now
            )
        await send_grouped_event_alert(
            _event(),
            settings=settings,
            client=client,
            now=now + timedelta(seconds=1),
        )

    assert attempts == 2


@pytest.mark.asyncio
async def test_broken_grouping_state_fails_open_and_sends_the_alert(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[httpx.Request] = []

    class BrokenStore:
        def __init__(self, _settings: Settings) -> None:
            raise OSError("notification ledger unavailable")

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={"ok": True, "result": {"message_id": 11}},
        )

    monkeypatch.setattr(telegram_module, "TelegramNotificationStore", BrokenStore)
    settings = _settings(
        telegram_notification_state_path=tmp_path / "notifications.sqlite",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await send_grouped_event_alert(_event(), settings=settings, client=client)

    assert len(requests) == 1
    assert requests[0].url.path.endswith("/sendMessage")
