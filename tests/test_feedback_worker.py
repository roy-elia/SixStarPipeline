"""Hermetic tests for post-publication Telegram feedback capture."""

from __future__ import annotations

import argparse
import json

import httpx
import pytest

from config import Settings
from feedback_worker import (
    AUTH_FAILURE_RETRY_SECONDS,
    EXIT_ALREADY_RUNNING,
    EXIT_RETRYABLE_TELEGRAM,
    EXIT_TELEGRAM_AUTH_FAILED,
    EXIT_TELEGRAM_REQUEST_FAILED,
    command_reply_for_update,
    feedback_from_update,
    main,
    run_feedback_loop,
    _handle_tiktok_handoff_callback,
    _transport_retry_delay,
)
from models import Platform
from services.telegram import (
    HumanApprovalService,
    RetryableTelegramError,
    TelegramAuthError,
)
from services.telegram_review_registry import TelegramReviewLink, TelegramReviewRegistry
from scheduler import single_instance_lock


def test_feedback_worker_scopes_replies_to_completed_review(tmp_path) -> None:
    settings = Settings(
        mock_mode=False,
        mock_telegram=False,
        mock_publisher=True,
        telegram_bot_token="123:secret",
        telegram_chat_id="123456789",
        telegram_allowed_user_ids={123456789},
        telegram_review_registry_path=tmp_path / "telegram-reviews.sqlite",
        _env_file=None,
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: None))
    service = HumanApprovalService(settings=settings, client=client)
    registry = TelegramReviewRegistry.from_settings(settings)
    registry.register(
        TelegramReviewLink(
            message_id=152,
            thread_id="thread-1",
            render_id="render-1",
            content_sha256="a" * 64,
            approved=True,
            status="published",
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            origin_account="example_creator_b",
            source_id="source-1",
        )
    )

    update = {
        "message": {
            "message_id": 153,
            "chat": {"id": 123456789},
            "from": {"id": 123456789},
            "text": "The video is squished and the text covers the shots.",
            "reply_to_message": {"message_id": 152},
        }
    }
    link, feedback = feedback_from_update(
        update,
        service=service,
        registry=registry,
    )

    assert link.message_id == 152
    assert feedback.approved is True
    assert {category.value for category in feedback.categories} == {
        "squished_video",
        "text_obstructs_action",
    }


@pytest.mark.asyncio
async def test_once_worker_reports_retryable_telegram_timeout_without_traceback() -> None:
    async def failing_poller(**_kwargs) -> int:
        raise RetryableTelegramError(None, "temporary Telegram timeout")

    result = await run_feedback_loop(
        args=argparse.Namespace(once=True, interval=0.01),
        settings=object(),
        service=object(),
        registry=object(),
        poller=failing_poller,
    )

    assert result == EXIT_RETRYABLE_TELEGRAM


@pytest.mark.asyncio
async def test_feedback_worker_exits_when_another_listener_owns_lock(
    tmp_path,
) -> None:
    lock_path = tmp_path / "feedback.lock"

    with single_instance_lock(lock_path):
        result = await main(("--once", "--lock-path", str(lock_path)))

    assert result == EXIT_ALREADY_RUNNING


@pytest.mark.asyncio
async def test_continuous_worker_recovers_after_retryable_telegram_timeout() -> None:
    calls = 0
    delays: list[float] = []

    class StopWorker(Exception):
        pass

    async def poller(**_kwargs) -> int:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RetryableTelegramError(None, "temporary Telegram timeout")
        raise StopWorker

    async def sleeper(delay: float) -> None:
        delays.append(delay)

    with pytest.raises(StopWorker):
        await run_feedback_loop(
            args=argparse.Namespace(once=False, interval=0.01),
            settings=object(),
            service=object(),
            registry=object(),
            poller=poller,
            sleeper=sleeper,
        )

    assert calls == 2
    assert delays == [2.0]


def test_transport_backoff_reaches_a_bounded_slow_probe(monkeypatch) -> None:
    monkeypatch.setattr("feedback_worker.random.uniform", lambda _low, _high: 1.0)

    assert _transport_retry_delay(4, interval=2) == 16
    assert _transport_retry_delay(8, interval=2) == 256
    assert _transport_retry_delay(20, interval=2) == 300


@pytest.mark.asyncio
async def test_continuous_worker_survives_non_retryable_telegram_status() -> None:
    calls = 0
    delays: list[float] = []

    class StopWorker(Exception):
        pass

    async def poller(**_kwargs) -> int:
        nonlocal calls
        calls += 1
        if calls == 1:
            # What _raise_for_telegram_status raises for 401 or 403.
            raise RuntimeError("Telegram request failed")
        raise StopWorker

    async def sleeper(delay: float) -> None:
        delays.append(delay)

    with pytest.raises(StopWorker):
        await run_feedback_loop(
            args=argparse.Namespace(once=False, interval=0.01),
            settings=object(),
            service=object(),
            registry=object(),
            poller=poller,
            sleeper=sleeper,
        )

    assert calls == 2
    assert delays == [AUTH_FAILURE_RETRY_SECONDS]


@pytest.mark.asyncio
async def test_revoked_token_alerts_once_and_keeps_backing_off() -> None:
    calls = 0
    alerts: list[str] = []
    delays: list[float] = []

    class StopWorker(Exception):
        pass

    async def poller(**_kwargs) -> int:
        nonlocal calls
        calls += 1
        if calls <= 3:
            raise TelegramAuthError(401)
        raise StopWorker

    async def sleeper(delay: float) -> None:
        delays.append(delay)

    async def alerter(message: str) -> None:
        alerts.append(message)

    with pytest.raises(StopWorker):
        await run_feedback_loop(
            args=argparse.Namespace(once=False, interval=0.01),
            settings=object(),
            service=object(),
            registry=object(),
            poller=poller,
            sleeper=sleeper,
            alerter=alerter,
        )

    assert calls == 4
    # Paged once, then retried on the slow floor instead of hammering a doomed call.
    assert len(alerts) == 1
    assert "401" in alerts[0]
    assert delays == [AUTH_FAILURE_RETRY_SECONDS] * 3


@pytest.mark.asyncio
async def test_once_worker_reports_revoked_token_distinctly() -> None:
    alerts: list[str] = []

    async def failing_poller(**_kwargs) -> int:
        raise TelegramAuthError(403)

    async def alerter(message: str) -> None:
        alerts.append(message)

    result = await run_feedback_loop(
        args=argparse.Namespace(once=True, interval=0.01),
        settings=object(),
        service=object(),
        registry=object(),
        poller=failing_poller,
        alerter=alerter,
    )

    assert result == EXIT_TELEGRAM_AUTH_FAILED
    assert len(alerts) == 1


@pytest.mark.asyncio
async def test_once_worker_reports_non_retryable_telegram_status() -> None:
    async def failing_poller(**_kwargs) -> int:
        raise RuntimeError("Telegram request failed")

    result = await run_feedback_loop(
        args=argparse.Namespace(once=True, interval=0.01),
        settings=object(),
        service=object(),
        registry=object(),
        poller=failing_poller,
    )

    assert result == EXIT_TELEGRAM_REQUEST_FAILED


@pytest.mark.asyncio
async def test_retry_log_identifies_the_failure_not_just_its_class(capsys) -> None:
    """Approvals arrive through this poll, so a silent failure stops publishing.

    A run once recorded 229 consecutive retries as nothing but
    "RetryableTelegramError", which cannot distinguish a network blip from a
    409 telling us a second poller is stealing the updates. The status code and
    the redacted reason both have to reach the log.
    """

    async def conflicted_poller(**_kwargs) -> int:
        raise RetryableTelegramError(409, "retryable Telegram HTTP status 409")

    result = await run_feedback_loop(
        args=argparse.Namespace(once=True, interval=0.01),
        settings=object(),
        service=object(),
        registry=object(),
        poller=conflicted_poller,
    )

    assert result == EXIT_RETRYABLE_TELEGRAM
    record = json.loads(
        [
            line
            for line in capsys.readouterr().out.splitlines()
            if "telegram_transport_retry" in line
        ][-1]
    )
    assert record["status_code"] == 409
    assert "409" in record["reason"]


def _command_settings(tmp_path) -> Settings:
    return Settings(
        mock_mode=False,
        mock_telegram=False,
        mock_publisher=True,
        telegram_bot_token="123:secret",
        telegram_chat_id="123456789",
        telegram_allowed_user_ids={123456789},
        telegram_review_registry_path=tmp_path / "telegram-reviews.sqlite",
        publish_ledger_path=tmp_path / "publish_ledger.sqlite",
        candidate_queue_path=tmp_path / "candidate_queue.sqlite",
        _env_file=None,
    )


def _command_update(text: str, *, user_id: int = 123456789, reply_to: int | None = None):
    message = {
        "chat": {"id": 123456789},
        "from": {"id": user_id},
        "text": text,
    }
    if reply_to is not None:
        message["reply_to_message"] = {"message_id": reply_to}
    return {"update_id": 5, "message": message}


def _command_parts(tmp_path):
    from services.publish_ledger import PublishLedger

    settings = _command_settings(tmp_path)
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: None))
    return (
        HumanApprovalService(settings=settings, client=client),
        TelegramReviewRegistry.from_settings(settings),
        PublishLedger(settings),
    )


@pytest.mark.asyncio
async def test_tiktok_action_button_reconciles_without_stealing_approval_callbacks(
    tmp_path,
) -> None:
    settings = _command_settings(tmp_path)
    registry = TelegramReviewRegistry.from_settings(settings)
    from services.publish_ledger import PublishLedger

    ledger = PublishLedger(settings)
    render_id = "remotion-a1b2c3d4e5f6"
    registry.register(
        TelegramReviewLink(
            message_id=152,
            thread_id="thread-1",
            render_id=render_id,
            content_sha256="a" * 64,
            approved=True,
            status="drafted",
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
        )
    )
    ledger.claim(
        thread_id="thread-1",
        source_platform=Platform.YOUTUBE_SHORTS,
        source_key="youtube:source-1",
        destination_platform=Platform.TIKTOK,
        render_id=render_id,
        content_sha256="a" * 64,
    )
    ledger.mark_drafted("thread-1", Platform.TIKTOK, render_id, "publish-1")

    class Service:
        answers: list[str] = []
        cleared = False
        replies: list[str] = []

        def _callback_is_authorized(self, _callback) -> bool:
            return True

        async def _answer_callback_query(self, _callback_id, message) -> None:
            self.answers.append(message)

        async def _clear_inline_keyboard(self, _message) -> None:
            self.cleared = True

        async def send_rendered(self, rendered) -> None:
            self.replies.append(rendered.plain)

    service = Service()
    handled = await _handle_tiktok_handoff_callback(
        {
            "callback_query": {
                "id": "callback-1",
                "data": "tiktok_published:a1b2c3d4e5f6",
                "message": {"message_id": 99, "chat": {"id": 123456789}},
            }
        },
        service=service,
        registry=registry,
        ledger=ledger,
        settings=settings,
    )

    record = ledger.record_for("thread-1", Platform.TIKTOK, render_id)
    assert handled is True
    assert record is not None and record["status"] == "success"
    assert service.answers == ["Recorded"]
    assert service.cleared is True
    assert "published" in service.replies[0]


def test_an_authorized_command_gets_an_answer(tmp_path) -> None:
    service, registry, ledger = _command_parts(tmp_path)

    reply = command_reply_for_update(
        _command_update("/help"),
        service=service,
        registry=registry,
        ledger=ledger,
        destination_platform=Platform.YOUTUBE_SHORTS,
    )

    assert reply is not None
    assert "/status" in reply.plain


def test_a_stranger_cannot_drive_the_pipeline_by_typing_a_command(tmp_path) -> None:
    """Commands reach the same authorization gate feedback already passes."""

    service, registry, ledger = _command_parts(tmp_path)

    reply = command_reply_for_update(
        _command_update("/search everything", user_id=999),
        service=service,
        registry=registry,
        ledger=ledger,
        destination_platform=Platform.YOUTUBE_SHORTS,
    )

    assert reply is None
    assert registry.pending_requests() == []


def test_review_prose_is_left_alone_for_the_feedback_store(tmp_path) -> None:
    service, registry, ledger = _command_parts(tmp_path)

    reply = command_reply_for_update(
        _command_update("the crop is too tight"),
        service=service,
        registry=registry,
        ledger=ledger,
        destination_platform=Platform.YOUTUBE_SHORTS,
    )

    assert reply is None


def test_a_command_replying_to_a_review_targets_that_video(tmp_path) -> None:
    service, registry, ledger = _command_parts(tmp_path)
    registry.register(
        TelegramReviewLink(
            message_id=152,
            thread_id="thread-1",
            render_id="remotion-a1b2c3d4e5f6",
            content_sha256="a" * 64,
            approved=True,
            status="failed",
            source_platform=Platform.TIKTOK,
            destination_platform=Platform.YOUTUBE_SHORTS,
        )
    )

    reply = command_reply_for_update(
        _command_update("/retry", reply_to=152),
        service=service,
        registry=registry,
        ledger=ledger,
        destination_platform=Platform.YOUTUBE_SHORTS,
    )

    assert "a1b2c3" in reply.plain
    assert registry.pending_requests()[0]["video_id"] == "a1b2c3"
