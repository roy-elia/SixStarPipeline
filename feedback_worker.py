"""Persist Telegram replies to completed render reviews."""

from __future__ import annotations

import argparse
import asyncio
import json
import random
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Sequence

from config import get_settings
from models import Platform
from scheduler import AlreadyRunningError, single_instance_lock
from services.publish_ledger import PublishLedger
from services.reviewer_feedback import (
    FeedbackStore,
    ReviewerFeedback,
    classify_feedback,
    sanitize_feedback_text,
)
from services.telegram import (
    HumanApprovalService,
    RetryableTelegramError,
    TelegramAuthError,
    send_operational_alert,
)
from services.telegram_command_runner import respond_to_command
from services.telegram_format import RenderedMessage
from services.telegram_review_registry import TelegramReviewLink, TelegramReviewRegistry


#: The live publishing route. Commands report on and queue work for this one.
COMMAND_DESTINATION = Platform.YOUTUBE_SHORTS


EXIT_RETRYABLE_TELEGRAM = 75

# Update id of the approval tap this worker is holding for approval_worker.py,
# so a stranded decision is logged once instead of on every poll.
_deferred_callback_update_id: int | None = None
EXIT_ALREADY_RUNNING = 73
EXIT_TELEGRAM_REQUEST_FAILED = 74
EXIT_TELEGRAM_AUTH_FAILED = 76
AUTH_FAILURE_RETRY_SECONDS = 60.0
TRANSPORT_RETRY_MAX_SECONDS = 300.0
TRANSPORT_RETRY_JITTER_AFTER = 4
DEFAULT_LOCK_PATH = Path("runs/feedback_worker.lock")


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Persist authorized Telegram replies to completed video reviews."
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Poll once and exit instead of running continuously.",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=2.0,
        help="Seconds between polls when no update is available.",
    )
    parser.add_argument(
        "--lock-path",
        type=Path,
        default=DEFAULT_LOCK_PATH,
        help="Private non-blocking singleton lock for the Telegram update consumer.",
    )
    args = parser.parse_args(argv)
    if args.interval <= 0:
        parser.error("--interval must be positive")
    return args


def feedback_from_update(
    update: dict[str, Any],
    *,
    service: HumanApprovalService,
    registry: TelegramReviewRegistry,
) -> tuple[TelegramReviewLink, ReviewerFeedback] | None:
    """Convert one authorized reply to a scoped, typed feedback record."""

    message = update.get("message")
    if not isinstance(message, dict) or not service._message_is_authorized(message):
        return None
    replied = message.get("reply_to_message")
    reply_id = replied.get("message_id") if isinstance(replied, dict) else None
    if not isinstance(reply_id, int):
        return None
    link = registry.get(reply_id)
    if link is None or link.status == "pending":
        return None
    submitted = sanitize_feedback_text(str(message.get("text") or ""))
    if not submitted:
        return None
    return link, ReviewerFeedback(
        thread_id=link.thread_id,
        render_id=link.render_id,
        content_sha256=link.content_sha256,
        approved=link.approved,
        feedback_text=submitted,
        categories=classify_feedback(submitted),
        source_platform=link.source_platform,
        destination_platform=link.destination_platform,
        origin_account=link.origin_account,
        source_id=link.source_id,
    )


def command_reply_for_update(
    update: dict[str, Any],
    *,
    service: HumanApprovalService,
    registry: TelegramReviewRegistry,
    ledger: PublishLedger,
    destination_platform: Platform = COMMAND_DESTINATION,
    settings: Any = None,
) -> RenderedMessage | None:
    """Answer an authorized command, or return None so feedback capture proceeds.

    Commands pass the same chat and reviewer gate replies already pass, so a
    stranger cannot drive the pipeline by typing one.
    """

    message = update.get("message")
    if not isinstance(message, dict) or not service._message_is_authorized(message):
        return None
    replied = message.get("reply_to_message")
    reply_id = replied.get("message_id") if isinstance(replied, dict) else None
    return respond_to_command(
        str(message.get("text") or ""),
        registry=registry,
        ledger=ledger,
        destination_platform=destination_platform,
        reply_to_message_id=reply_id if isinstance(reply_id, int) else None,
        settings=settings,
    )


async def poll_once(
    *,
    settings: Any,
    service: HumanApprovalService,
    registry: TelegramReviewRegistry,
    ledger: PublishLedger | None = None,
) -> int:
    """Consume one bounded batch of Telegram updates and persist replies."""

    global _deferred_callback_update_id
    recorded = 0
    resolved_ledger = ledger or PublishLedger(settings)
    async with service._poller_lock():
        updates = await service._get_updates(
            offset=registry.cursor(),
            timeout=settings.telegram_poll_timeout_seconds,
        )
        feedback_store = FeedbackStore.from_settings(settings)
        for update in updates:
            if not isinstance(update, dict):
                continue
            if isinstance(update.get("callback_query"), dict):
                if await _handle_tiktok_handoff_callback(
                    update,
                    service=service,
                    registry=registry,
                    ledger=resolved_ledger,
                    settings=settings,
                ):
                    update_id = update.get("update_id")
                    if isinstance(update_id, int):
                        registry.advance_cursor(update_id + 1)
                    continue
                # Approve and Reject taps belong to approval_worker.py. Telegram
                # drops every update below the offset we send, so confirming one
                # here would delete a decision the reviewer already made before
                # the approval worker can read it. Stop the batch and leave the
                # cursor on the tap; a reviewer who answers after the approval
                # window closed still gets their answer honoured.
                deferred = update.get("update_id")
                if deferred != _deferred_callback_update_id:
                    _deferred_callback_update_id = deferred
                    print(
                        json.dumps(
                            {
                                "feedback_worker": "approval_callback_deferred",
                                "update_id": deferred,
                            }
                        ),
                        flush=True,
                    )
                break
            # Commands are checked first so "/retry a1b2c3" is not filed as a
            # note about the video's content.
            reply = command_reply_for_update(
                update,
                service=service,
                registry=registry,
                ledger=resolved_ledger,
                settings=settings,
            )
            if reply is not None:
                await service.send_rendered(reply)
            else:
                candidate = feedback_from_update(
                    update,
                    service=service,
                    registry=registry,
                )
                if candidate is not None:
                    _link, review = candidate
                    feedback_store.record(review)
                    await service._send_feedback_acknowledgement(review.categories)
                    recorded += 1
            update_id = update.get("update_id")
            if isinstance(update_id, int):
                registry.advance_cursor(update_id + 1)
                _deferred_callback_update_id = None
    return recorded


async def _handle_tiktok_handoff_callback(
    update: dict[str, Any],
    *,
    service: HumanApprovalService,
    registry: TelegramReviewRegistry,
    ledger: PublishLedger,
    settings: Any,
) -> bool:
    """Apply only action-center callbacks; approval callbacks remain deferred."""

    callback = update.get("callback_query")
    if not isinstance(callback, dict):
        return False
    data = str(callback.get("data") or "")
    action, separator, reference = data.partition(":")
    if separator != ":" or action not in {"tiktok_published", "tiktok_failed"}:
        return False
    callback_id = callback.get("id")
    if not service._callback_is_authorized(callback):
        if callback_id:
            await service._answer_callback_query(str(callback_id), "Not authorized")
        return True
    reply = respond_to_command(
        f"/{action} {reference}",
        registry=registry,
        ledger=ledger,
        destination_platform=COMMAND_DESTINATION,
        settings=settings,
    )
    if callback_id:
        await service._answer_callback_query(str(callback_id), "Recorded")
    message = callback.get("message")
    if isinstance(message, dict):
        await service._clear_inline_keyboard(message)
    if reply is not None:
        await service.send_rendered(reply)
    return True


async def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        with single_instance_lock(args.lock_path):
            settings = get_settings()
            registry = TelegramReviewRegistry.from_settings(settings)
            async with HumanApprovalService(settings=settings) as service:
                return await run_feedback_loop(
                    args=args,
                    settings=settings,
                    service=service,
                    registry=registry,
                )
    except AlreadyRunningError:
        print(
            json.dumps({"feedback_worker": "already_running"}),
            flush=True,
        )
        return EXIT_ALREADY_RUNNING


async def _default_alerter(message: str, *, settings: Any) -> None:
    """Page the operator once; a failed page must not end feedback capture."""

    try:
        await send_operational_alert(message, kind="error", settings=settings)
    except Exception:  # noqa: BLE001 - the alert is best effort by design
        print(
            json.dumps({"feedback_worker": "alert_failed"}),
            flush=True,
        )


async def run_feedback_loop(
    *,
    args: argparse.Namespace,
    settings: Any,
    service: HumanApprovalService,
    registry: TelegramReviewRegistry,
    poller: Callable[..., Awaitable[int]] = poll_once,
    sleeper: Callable[[float], Awaitable[None]] = asyncio.sleep,
    alerter: Callable[[str], Awaitable[None]] | None = None,
) -> int:
    """Keep transient and authoritative Telegram failures from ending the worker."""

    consecutive_failures = 0
    auth_alert_sent = False
    while True:
        try:
            await poller(settings=settings, service=service, registry=registry)
        except TelegramAuthError as exc:
            # A revoked token or removed bot never recovers by retrying, so the
            # operator is paged once and the retry slows to the backoff floor.
            consecutive_failures += 1
            _record_transport_failure(registry, f"telegram_http_{exc.status_code}")
            if not auth_alert_sent:
                auth_alert_sent = True
                await _emit_auth_alert(exc, settings=settings, alerter=alerter)
            print(
                json.dumps(
                    {
                        "feedback_worker": "telegram_auth_failed",
                        "status_code": exc.status_code,
                        "attempt": consecutive_failures,
                    }
                ),
                flush=True,
            )
            if args.once:
                return EXIT_TELEGRAM_AUTH_FAILED
            await sleeper(
                max(
                    AUTH_FAILURE_RETRY_SECONDS,
                    _transport_retry_delay(
                        consecutive_failures,
                        interval=float(args.interval),
                    ),
                )
            )
            continue
        except RetryableTelegramError as exc:
            consecutive_failures += 1
            _record_transport_failure(registry, _telegram_failure_code(exc))
            # Log the status code and the (already redacted) reason, not just
            # the class name. Approvals arrive through this poll, so when it
            # fails the whole pipeline silently stops publishing - and 229
            # consecutive retries once recorded nothing but "RetryableTelegram
            # Error", which is indistinguishable between a network blip and a
            # 409 telling us a second poller is stealing the updates.
            print(
                json.dumps(
                    {
                        "feedback_worker": "telegram_transport_retry",
                        "error": exc.__class__.__name__,
                        "status_code": exc.status_code,
                        "reason": str(exc),
                        "attempt": consecutive_failures,
                    }
                ),
                flush=True,
            )
            if args.once:
                return EXIT_RETRYABLE_TELEGRAM
            delay = _transport_retry_delay(
                consecutive_failures,
                interval=float(args.interval),
            )
            await sleeper(delay)
            continue
        except RuntimeError as exc:
            # A non-retryable Telegram status (401 or 403 after a bot token is
            # rotated or the bot is removed) needs an operator fix, not a fast
            # retry, but it must not end reviewer-feedback capture permanently.
            consecutive_failures += 1
            _record_transport_failure(registry, "telegram_request_failed")
            print(
                json.dumps(
                    {
                        "feedback_worker": "telegram_request_failed",
                        "error": exc.__class__.__name__,
                        "attempt": consecutive_failures,
                    }
                ),
                flush=True,
            )
            if args.once:
                return EXIT_TELEGRAM_REQUEST_FAILED
            await sleeper(
                max(
                    AUTH_FAILURE_RETRY_SECONDS,
                    _transport_retry_delay(
                        consecutive_failures,
                        interval=float(args.interval),
                    ),
                )
            )
            continue
        _record_transport_success(registry)
        consecutive_failures = 0
        auth_alert_sent = False
        if args.once:
            return 0
        await sleeper(args.interval)


def _transport_retry_delay(attempt: int, *, interval: float) -> float:
    """Back off long outages to five minutes, adding jitter after fast retries."""

    base = min(
        TRANSPORT_RETRY_MAX_SECONDS,
        max(interval, float(2 ** min(max(1, attempt), 9))),
    )
    if attempt <= TRANSPORT_RETRY_JITTER_AFTER:
        return base
    return min(TRANSPORT_RETRY_MAX_SECONDS, base * random.uniform(0.8, 1.2))


def _telegram_failure_code(exc: RetryableTelegramError) -> str:
    if exc.status_code is not None:
        return f"telegram_http_{exc.status_code}"
    reason = str(exc).casefold()
    for code in ("connecterror", "readtimeout", "readerror", "writetimeout"):
        if code in reason:
            return code
    return "telegram_transport_error"


def _record_transport_failure(
    registry: TelegramReviewRegistry,
    reason_code: str,
) -> None:
    try:
        registry.record_transport_failure(reason_code)
    except Exception:  # noqa: BLE001 - health telemetry cannot stop approvals
        return


def _record_transport_success(registry: TelegramReviewRegistry) -> None:
    try:
        registry.record_transport_success()
    except Exception:  # noqa: BLE001 - health telemetry cannot stop approvals
        return


async def _emit_auth_alert(
    exc: TelegramAuthError,
    *,
    settings: Any,
    alerter: Callable[[str], Awaitable[None]] | None,
) -> None:
    """Report a revoked Telegram credential exactly once per failure streak."""

    message = (
        f"Telegram rejected the bot credentials (HTTP {exc.status_code}). "
        "Reviewer feedback is not being recorded until the bot token or chat "
        "permission is restored."
    )
    if alerter is None:
        await _default_alerter(message, settings=settings)
        return
    await alerter(message)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
