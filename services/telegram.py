"""Asynchronous Telegram human approval wrapper."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import math
import os
import stat
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Protocol, Sequence
from uuid import uuid4

import httpx
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from config import Settings, get_settings, secret_value
from models import MAX_FEEDBACK_CATEGORIES, Platform
from services.checkpoint_security import (
    dedicated_storage_path,
    ensure_dedicated_storage_directory,
    open_private_file,
)
from services.media_integrity import probe_media_file, require_matching_sha256
from services.publisher import validate_local_video_source
from services.reviewer_feedback import (
    MAX_FEEDBACK_TEXT_LENGTH,
    FeedbackCategory,
    TelegramReviewOutcome,
    classify_feedback,
    sanitize_feedback_text,
)
from services.telegram_format import (
    NotificationEvent,
    RenderedMessage,
    escape_html,
    event_from_kind,
    render_event,
    safe_slice,
)
from services.telegram_notification_store import (
    NotificationAction,
    TelegramNotificationStore,
)


RETRYABLE_HTTP_STATUS_CODES = {408, 409, 425, 429, 500, 502, 503, 504}
TELEGRAM_AUTH_STATUS_CODES = {401, 403}
TELEGRAM_CAPTION_LIMIT = 1024
TELEGRAM_MESSAGE_LIMIT = 4096
#: Reject is one press only when nothing can be repaired. While rounds remain
#: it asks which part is wrong, and that answer is what the rebuild works from,
#: so the review is not settled until a reason is tapped. The copy has to say
#: so: a reviewer told only that Reject discards stops at the first press and
#: leaves the review waiting on a tap nobody asked them for.
APPROVAL_CAPTION_SUFFIX = (
    "\n\nThe exact post details are in the reply below. "
    "Next: Tap Approve to publish or Reject to discard."
)
APPROVAL_CAPTION_SUFFIX_REVISABLE = (
    "\n\nThe exact post details are in the reply below. "
    "Next: Tap Approve to publish, or Reject to choose a reason and say what "
    "should change."
)

# Only reasons the pipeline can currently repair are offered. A button that
# files a reason nothing acts on is worse than no button: it reads as a promise
# the loop cannot keep. "Other" is the honest home for everything else - it
# stores the note and ends the run, which is what used to happen to all of them.
REJECT_REASONS: tuple[tuple[FeedbackCategory, str], ...] = (
    (FeedbackCategory.BAD_METADATA, "Bad title/caption"),
    (FeedbackCategory.WEAK_HOOK, "Weak hook"),
    (FeedbackCategory.TOO_LONG, "Too long"),
    (FeedbackCategory.SOURCE_WATERMARK, "Watermark visible"),
    (FeedbackCategory.WEAK_MOMENT, "Wrong moment"),
    (FeedbackCategory.BORING_SOURCE, "Wrong clip"),
    (FeedbackCategory.OTHER, "Other"),
)


@dataclass(frozen=True, slots=True)
class TelegramReviewSession:
    """A completed review and its server-side Telegram message reference."""

    outcome: TelegramReviewOutcome
    details_message_id: int | None


class RetryableTelegramError(RuntimeError):
    """Retryable Telegram request failure with redacted error text."""

    def __init__(self, status_code: int | None, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


class TelegramEntityError(RuntimeError):
    """Telegram refused our markup, so the same text can go out unformatted."""


class TelegramAuthError(RuntimeError):
    """Non-retryable Telegram credential rejection, carrying no bot token.

    Subclasses RuntimeError so existing non-retryable handling keeps working
    while callers that must stop retrying a doomed call can catch it first.
    """

    def __init__(self, status_code: int) -> None:
        super().__init__(f"Telegram API rejected the bot credentials with status {status_code}")
        self.status_code = status_code


def _is_retryable_exception(exc: BaseException) -> bool:
    """Return True when an outbound request should be retried."""

    if isinstance(exc, RetryableTelegramError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in RETRYABLE_HTTP_STATUS_CODES
    return isinstance(exc, (httpx.TimeoutException, httpx.TransportError))


def _raise_for_retryable_status(response: httpx.Response) -> None:
    """Raise only for status codes that tenacity should retry."""

    if response.status_code in RETRYABLE_HTTP_STATUS_CODES:
        raise RetryableTelegramError(
            response.status_code,
            f"retryable Telegram HTTP status {response.status_code}",
        )


def _raise_for_telegram_status(response: httpx.Response) -> None:
    """Raise a redacted error for non-successful Telegram responses."""

    if response.status_code in TELEGRAM_AUTH_STATUS_CODES:
        raise TelegramAuthError(response.status_code)
    if response.status_code >= 400:
        raise RuntimeError(f"Telegram API request failed with status {response.status_code}")


class UpdateCursorStore(Protocol):
    """The one Telegram update offset both poll consumers ride.

    Structural rather than a concrete import so the approval path does not take
    a hard dependency on the review registry, and so tests can substitute a
    plain in-memory cursor.
    """

    def cursor(self) -> int | None: ...

    def advance_cursor(self, next_offset: int) -> None: ...


class HumanApprovalService:
    """Send rendered videos to Telegram and wait for approval callbacks."""

    def __init__(
        self,
        settings: Settings | None = None,
        client: httpx.AsyncClient | None = None,
        cursor_store: "UpdateCursorStore | None" = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._client = client or httpx.AsyncClient(timeout=self.settings.request_timeout_seconds)
        self._owns_client = client is None
        self._cursor_store = cursor_store

    def _updates_cursor(self) -> "UpdateCursorStore":
        """The offset shared with the feedback worker.

        Built lazily so constructing the service stays cheap and hermetic; the
        registry opens a SQLite file the moment it is asked for.
        """

        if self._cursor_store is None:
            from services.telegram_review_registry import TelegramReviewRegistry

            self._cursor_store = TelegramReviewRegistry.from_settings(self.settings)
        return self._cursor_store

    async def __aenter__(self) -> "HumanApprovalService":
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the owned HTTP client."""

        if self._owns_client:
            await self._client.aclose()

    async def send_for_approval(
        self,
        video_path: str,
        brief_summary: str,
        expected_sha256: str | None = None,
    ) -> bool:
        """Compatibility wrapper returning only the explicit review decision."""

        outcome = await self.send_for_review(
            video_path=video_path,
            brief_summary=brief_summary,
            expected_sha256=expected_sha256,
        )
        return outcome.approved

    async def send_for_review(
        self,
        video_path: str,
        brief_summary: str,
        expected_sha256: str | None = None,
    ) -> TelegramReviewOutcome:
        """Send a video and wait for scoped feedback plus an explicit decision."""

        session = await self.send_for_publish_review(
            video_path=video_path,
            brief_summary=brief_summary,
            expected_sha256=expected_sha256,
        )
        return session.outcome

    async def send_for_publish_review(
        self,
        video_path: str,
        brief_summary: str,
        expected_sha256: str | None = None,
        publish_target: Platform | None = None,
        rounds_remaining: int = 1,
        alternate_source_count: int = 0,
        qa_preview_paths: Sequence[str] = (),
        qa_preview_sha256: Sequence[str] = (),
        advisory_note: str | None = None,
    ) -> TelegramReviewSession:
        """Send a creator-facing review and return its opaque message handle.

        The callback contains only an unguessable approval id. The video path,
        metadata, and content digest remain in the worker's checkpoint state.

        ``rounds_remaining`` is how many revisions the run can still afford; at
        zero the reviewer is not offered a reason, because nothing could act on
        one.

        ``advisory_note`` is sent after the exact post details as its own
        message. It is not part of the digest-bound details, and a failure to
        deliver it never stops the review.
        """

        resolved = validate_local_video_source(video_path, self.settings)
        if expected_sha256 is not None:
            require_matching_sha256(resolved, expected_sha256)
        elif not self.settings.use_mock_telegram:
            raise ValueError("live approval requires the rendered asset SHA-256 digest")
        qa_previews = self._validate_qa_previews(
            resolved,
            qa_preview_paths,
            qa_preview_sha256,
        )

        if self.settings.use_mock_telegram:
            await asyncio.sleep(1)
            return TelegramReviewSession(
                outcome=TelegramReviewOutcome(approved=True),
                details_message_id=None,
            )

        async with self._poller_lock():
            approval_id = uuid4().hex
            publication_action = self._publication_action_summary(publish_target)
            # Built before the upload so an over-long brief fails closed without
            # leaving a live approval keyboard in the chat.
            summary_text = self._build_approval_text(
                brief_summary,
                rounds_remaining=rounds_remaining,
                publication_action=publication_action,
            )
            details_message = await self._send_approval_video(
                video_path=video_path,
                brief_summary=brief_summary,
                approval_id=approval_id,
                expected_sha256=expected_sha256,
                publish_target=publish_target,
                rounds_remaining=rounds_remaining,
                alternate_source_count=alternate_source_count,
            )
            details_message_id = details_message.get("message_id")
            if not isinstance(details_message_id, int):
                raise ValueError("Telegram approval details are missing message_id")
            try:
                await self._send_qa_previews(
                    qa_previews,
                    reply_to_message_id=details_message_id,
                )
                summary_message = await self._send_text(
                    summary_text,
                    reply_to_message_id=details_message_id,
                )
                summary_message_id = summary_message.get("message_id")
                if not isinstance(summary_message_id, int):
                    raise ValueError("Telegram approval summary is missing message_id")
                if advisory_note:
                    try:
                        await self._send_text(
                            advisory_note,
                            reply_to_message_id=details_message_id,
                        )
                    except Exception:  # noqa: BLE001 - advisory; the review stands
                        pass
            except BaseException:
                # The video is already in the chat with a live keyboard. Nothing
                # will poll for its callbacks once this review aborts, so the
                # buttons must not stay tappable.
                await self._discard_review_keyboard(details_message_id)
                raise
            try:
                outcome = await self._wait_for_review(
                    approval_id,
                    details_message_id=details_message_id,
                    summary_message_id=summary_message_id,
                    rounds_remaining=rounds_remaining,
                )
            except BaseException:
                # A timed-out or failed poller cannot consume this callback.
                # Retire the old controls before a later cycle sends a fresh
                # review for the same render.
                await self._discard_review_keyboard(details_message_id)
                raise
            return TelegramReviewSession(
                outcome=outcome,
                details_message_id=details_message_id,
            )

    @staticmethod
    def _validate_qa_previews(
        video: Path,
        preview_paths: Sequence[str],
        preview_sha256: Sequence[str],
    ) -> tuple[Path, ...]:
        """Bind owner-only QA images to the same render directory and hashes."""

        if len(preview_paths) != len(preview_sha256):
            raise ValueError("watermark QA previews are missing digest evidence")
        if len(preview_paths) > 8:
            raise ValueError("watermark QA preview count exceeds its bound")
        resolved: list[Path] = []
        for raw, expected in zip(preview_paths, preview_sha256):
            candidate = Path(raw).expanduser()
            if candidate.is_symlink():
                raise ValueError("watermark QA preview cannot be a symlink")
            path = candidate.resolve(strict=True)
            if (
                path.parent != video.parent
                or path.suffix.casefold() != ".png"
                or ".watermark-qa-" not in path.name
            ):
                raise ValueError("watermark QA preview must be a PNG beside the render")
            if stat.S_IMODE(path.stat().st_mode) & 0o077:
                raise ValueError("watermark QA preview must be owner-only")
            require_matching_sha256(path, expected)
            resolved.append(path)
        return tuple(resolved)

    async def _send_qa_previews(
        self,
        previews: Sequence[Path],
        *,
        reply_to_message_id: int,
    ) -> None:
        """Send repair evidence privately in the configured approval chat."""

        chat_id = self._require_chat_id()
        for index, preview in enumerate(previews, start=1):
            with preview.open("rb") as handle:
                response = await self._post_telegram(
                    self._telegram_method_url("sendPhoto"),
                    data={
                        "chat_id": chat_id,
                        "caption": (
                            f"Watermark QA {index}/{len(previews)}: "
                            "original, repaired, amplified difference"
                        ),
                        "reply_to_message_id": str(reply_to_message_id),
                    },
                    files={"photo": (preview.name, handle, "image/png")},
                )
            _raise_for_retryable_status(response)
            _raise_for_telegram_status(response)

    @retry(
        # The only outbound call that was not retried, and the most expensive
        # one to lose: the ledger's UNIQUE (source, destination) row means a
        # cycle ended by a blip here burns that source permanently. A duplicate
        # review message is the cheaper failure, and approval stays digest-bound
        # so only one of them can ever publish.
        retry=retry_if_exception(_is_retryable_exception),
        wait=wait_exponential(multiplier=1, min=1, max=30),
        stop=stop_after_attempt(3),
        reraise=True,
    )
    async def _send_approval_video(
        self,
        video_path: str,
        brief_summary: str,
        approval_id: str,
        expected_sha256: str | None,
        publish_target: Platform | None = None,
        rounds_remaining: int = 1,
        alternate_source_count: int = 0,
    ) -> dict[str, Any]:
        """Upload the rendered video for review with inline approval controls."""

        resolved = validate_local_video_source(video_path, self.settings)
        if expected_sha256 is None:
            raise ValueError("approval upload requires the rendered asset SHA-256 digest")
        require_matching_sha256(resolved, expected_sha256)
        if resolved.stat().st_size > self.settings.telegram_max_video_bytes:
            raise ValueError(
                "rendered video is too large for an in-chat review; approval failed closed"
            )

        chat_id = self._require_chat_id()
        caption = self._build_approval_caption(
            brief_summary,
            publish_target,
            is_sandbox=self.settings.use_mock_publisher,
            rounds_remaining=rounds_remaining,
            queue_enabled=self.settings.candidate_queue_enabled,
        )
        video_metadata: dict[str, str] = {}
        try:
            media_info = await probe_media_file(resolved, self.settings)
        except (OSError, ValueError):
            # Rendered pipeline assets were already probed. Keeping this best-effort
            # preserves the service's small-file request-shape tests and callers.
            pass
        else:
            video_metadata = {
                "width": str(media_info.width),
                "height": str(media_info.height),
                "duration": str(max(1, math.ceil(media_info.duration_seconds))),
            }
        reply_markup = self._reply_markup(
            approval_id,
            publish_target,
            queue_enabled=self.settings.candidate_queue_enabled,
            rounds_remaining=rounds_remaining,
            alternate_source_count=alternate_source_count,
        )
        with resolved.open("rb") as handle:
            response = await self._post_telegram(
                self._telegram_method_url("sendVideo"),
                data={
                    "chat_id": chat_id,
                    "caption": caption,
                    # Telegram expects reply_markup as a JSON string for
                    # multipart sendVideo requests.
                    "reply_markup": json.dumps(reply_markup, separators=(",", ":")),
                    "supports_streaming": "true",
                    **video_metadata,
                },
                files={"video": (resolved.name, handle, "video/mp4")},
            )
        _raise_for_retryable_status(response)
        _raise_for_telegram_status(response)
        result = self._telegram_result(response.json())
        if not isinstance(result, dict):
            raise ValueError("Telegram sendVideo result must be an object")
        return result

    async def _discard_review_keyboard(self, details_message_id: int) -> None:
        """Retract an approval keyboard that no poller will ever consume."""

        try:
            await self._clear_inline_keyboard(
                {
                    "chat": {"id": self._require_chat_id()},
                    "message_id": details_message_id,
                }
            )
        except Exception:  # noqa: BLE001 - the original review failure must surface
            pass

    @staticmethod
    def _reply_markup(
        approval_id: str,
        publish_target: Platform | None = None,
        *,
        queue_enabled: bool = False,
        rounds_remaining: int = 1,
        alternate_source_count: int = 0,
    ) -> dict[str, Any]:
        """Inline review keyboard keyed by the unguessable approval id."""

        approve_label = "Approve"
        if queue_enabled and publish_target == Platform.TIKTOK:
            approve_label = "Approve & Queue for TikTok"
        elif queue_enabled and publish_target == Platform.YOUTUBE_SHORTS:
            approve_label = "Approve & Queue for YouTube"
        elif publish_target == Platform.TIKTOK:
            approve_label = "Approve & Publish to TikTok"
        elif publish_target == Platform.YOUTUBE_SHORTS:
            approve_label = "Approve & Publish to YouTube"

        rows: list[list[dict[str, str]]] = [
            [
                {
                    "text": approve_label,
                    "callback_data": f"approve:{approval_id}",
                },
                {"text": "Reject", "callback_data": f"reject:{approval_id}"},
            ]
        ]
        if rounds_remaining > 0:
            shortcuts = [
                {
                    "text": "Revise metadata",
                    "callback_data": (
                        f"reason:{FeedbackCategory.BAD_METADATA.value}:{approval_id}"
                    ),
                }
            ]
            if alternate_source_count > 0:
                shortcuts.append(
                    {
                        "text": f"Use backup ({alternate_source_count})",
                        "callback_data": (
                            f"reason:{FeedbackCategory.BORING_SOURCE.value}:{approval_id}"
                        ),
                    }
                )
            rows.append(shortcuts)
        rows.append(
            [
                {
                    "text": "Add feedback",
                    "callback_data": f"feedback:{approval_id}",
                }
            ]
        )
        return {"inline_keyboard": rows}

    @staticmethod
    def _reason_markup(
        approval_id: str,
        rounds_remaining: int = 1,
    ) -> dict[str, Any] | None:
        """Reason keyboard shown after Reject, keyed by the same approval id.

        Returns ``None`` when no revision rounds remain, so Reject stays the
        single terminal press it has always been. Asking why, when nothing can
        be done about the answer, would be a promise the loop cannot keep.
        """

        if rounds_remaining <= 0:
            return None
        return {
            "inline_keyboard": [
                [
                    {
                        "text": label,
                        "callback_data": f"reason:{category.value}:{approval_id}",
                    }
                ]
                for category, label in REJECT_REASONS
            ]
        }

    async def _wait_for_review(
        self,
        approval_id: str,
        *,
        details_message_id: int | None,
        summary_message_id: int | None = None,
        rounds_remaining: int = 1,
    ) -> TelegramReviewOutcome:
        """Wait for scoped text feedback and a matching terminal button press.

        ``rounds_remaining`` is how many revisions the run can still afford. At
        zero the reason list is never offered, because a reason nothing can act
        on is a question asked for show.
        """

        deadline = time.monotonic() + self.settings.telegram_approval_timeout_seconds
        # Telegram deletes every update below the offset it is handed, so a
        # private cursor here would acknowledge the feedback worker's unread
        # backlog and leave its persisted offset pointing at a gap that is never
        # redelivered. Both consumers ride one offset instead.
        cursor = self._updates_cursor()
        offset: int | None = cursor.cursor()
        feedback_text: str | None = None
        categories: list[FeedbackCategory] = []
        feedback_prompt_ids: set[int] = set()
        pending_rejection: object | None = None

        while time.monotonic() < deadline:
            remaining = max(1, int(deadline - time.monotonic()))
            timeout = min(self.settings.telegram_poll_timeout_seconds, remaining)
            updates = await self._get_updates(offset=offset, timeout=timeout)

            for update in updates:
                update_id = update.get("update_id")
                if isinstance(update_id, int):
                    advanced = max(offset or 0, update_id + 1)
                    if advanced != offset:
                        offset = advanced
                        cursor.advance_cursor(offset)

                message = update.get("message")
                if isinstance(message, dict):
                    allowed_reply_ids = set(feedback_prompt_ids)
                    if details_message_id is not None:
                        allowed_reply_ids.add(details_message_id)
                    if summary_message_id is not None:
                        allowed_reply_ids.add(summary_message_id)
                    if (
                        self._message_is_authorized(message)
                        and self._message_replies_to(message, allowed_reply_ids)
                    ):
                        submitted = sanitize_feedback_text(str(message.get("text") or ""))
                        if submitted:
                            feedback_text = self._merge_feedback(feedback_text, submitted)
                            categories = list(
                                dict.fromkeys(
                                    [*categories, *classify_feedback(submitted)]
                                )
                            )[:MAX_FEEDBACK_CATEGORIES]
                            await self._send_feedback_acknowledgement(categories)

                callback_query = update.get("callback_query")
                if not isinstance(callback_query, dict):
                    continue

                data = str(callback_query.get("data") or "")
                expected_actions = {
                    f"approve:{approval_id}",
                    f"reject:{approval_id}",
                    f"feedback:{approval_id}",
                    # Reasons are enumerated rather than prefix-matched, so a
                    # callback still has to name both a known reason and this
                    # exact approval to be heard at all.
                    *(
                        f"reason:{category.value}:{approval_id}"
                        for category, _label in REJECT_REASONS
                    ),
                }
                if data not in expected_actions:
                    continue
                if not self._callback_is_authorized(callback_query):
                    callback_query_id = callback_query.get("id")
                    if callback_query_id:
                        await self._answer_callback_query(
                            callback_query_id=str(callback_query_id),
                            text="Unauthorized",
                        )
                    continue
                callback_message = callback_query.get("message")
                if not self._callback_matches_details(
                    callback_message,
                    details_message_id=details_message_id,
                ):
                    continue

                callback_query_id = callback_query.get("id")
                if data.startswith("feedback:"):
                    if callback_query_id:
                        await self._answer_callback_query(
                            callback_query_id=str(callback_query_id),
                            text="Reply with your feedback",
                        )
                    prompt_id = await self._send_feedback_prompt(details_message_id)
                    feedback_prompt_ids.add(prompt_id)
                    continue

                if data.startswith("reject:"):
                    reason_markup = self._reason_markup(
                        approval_id, rounds_remaining=rounds_remaining
                    )
                    if reason_markup is None:
                        # Nothing left to spend on a repair, so Reject stays the
                        # single terminal press it has always been.
                        if callback_query_id:
                            await self._answer_callback_query(
                                callback_query_id=str(callback_query_id),
                                text="Rejected",
                            )
                        await self._finalize_review_message(
                            callback_message, approved=False
                        )
                        return TelegramReviewOutcome(
                            approved=False,
                            feedback_text=feedback_text,
                            categories=categories,
                        )
                    if callback_query_id:
                        await self._answer_callback_query(
                            callback_query_id=str(callback_query_id),
                            text="Why?",
                        )
                    await self._replace_inline_keyboard(callback_message, reason_markup)
                    # Held so the press is not lost if the reason never comes.
                    # The reviewer has already said no; letting that expire as a
                    # timeout records no decision at all and leaves the run
                    # waiting on a tap they may never make.
                    pending_rejection = callback_message
                    continue

                if data.startswith("reason:"):
                    _prefix, raw_reason, _identifier = data.split(":", 2)
                    reason = FeedbackCategory(raw_reason)
                    if callback_query_id:
                        await self._answer_callback_query(
                            callback_query_id=str(callback_query_id),
                            text="Rejected",
                        )
                    await self._finalize_review_message(callback_message, approved=False)
                    return TelegramReviewOutcome(
                        approved=False,
                        feedback_text=feedback_text,
                        categories=categories,
                        reason=reason,
                    )

                approved = data.startswith("approve:")

                if callback_query_id:
                    await self._answer_callback_query(
                        callback_query_id=str(callback_query_id),
                        text="Approved" if approved else "Rejected",
                    )

                await self._finalize_review_message(callback_message, approved=approved)

                return TelegramReviewOutcome(
                    approved=approved,
                    feedback_text=feedback_text,
                    categories=categories,
                )

        if pending_rejection is not None:
            # Reject was pressed and only the reason went unanswered. Settling
            # it as a plain rejection keeps the decision the reviewer actually
            # made; it cannot publish anything, and no reason means the graph
            # ends the run rather than spending a render on a guess.
            await self._finalize_review_message(pending_rejection, approved=False)
            return TelegramReviewOutcome(
                approved=False,
                feedback_text=feedback_text,
                categories=categories,
            )

        raise TimeoutError("timed out waiting for Telegram approval callback")

    async def _finalize_review_message(
        self,
        callback_message: object,
        *,
        approved: bool,
    ) -> None:
        """Stamp the decision onto the review message and retire its keyboard.

        Shared by every terminal path so a rejection that went through the
        reason list is finished exactly like one that did not.
        """

        if not isinstance(callback_message, dict):
            return
        chat = (
            callback_message.get("chat")
            if isinstance(callback_message.get("chat"), dict)
            else {}
        )
        chat_id = chat.get("id")
        message_id = callback_message.get("message_id")
        if chat_id is None or message_id is None:
            await self._clear_inline_keyboard(callback_message)
            return

        is_sandbox = self.settings.use_mock_publisher
        status_msg = (
            "✅ Approved (Simulating Sandbox Post...)"
            if is_sandbox
            else "✅ Approved (Publishing Live...)"
        )
        if not approved:
            status_msg = "❌ Rejected (Canceled)"

        current_caption = str(callback_message.get("caption") or "")
        clean_caption = current_caption.replace(APPROVAL_CAPTION_SUFFIX, "")
        updated_caption = f"{clean_caption}\n\n*Status:* {status_msg}"

        try:
            await self._post_telegram(
                self._telegram_method_url("editMessageCaption"),
                json={
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "caption": updated_caption[:TELEGRAM_CAPTION_LIMIT],
                    "reply_markup": {"inline_keyboard": []},
                },
            )
        except Exception:  # noqa: BLE001 - a cosmetic edit cannot void a decision
            await self._clear_inline_keyboard(callback_message)

    @retry(
        retry=retry_if_exception(_is_retryable_exception),
        wait=wait_exponential(multiplier=1, min=1, max=30),
        stop=stop_after_attempt(3),
        reraise=True,
    )
    async def _get_updates(self, offset: int | None, timeout: int) -> list[dict[str, Any]]:
        """Poll Telegram for callback-query and reply-message updates."""

        payload: dict[str, Any] = {
            "timeout": timeout,
            "allowed_updates": ["callback_query", "message"],
        }
        if offset is not None:
            payload["offset"] = offset

        response = await self._post_telegram(
            self._telegram_method_url("getUpdates"),
            json=payload,
            timeout=timeout + 5,
        )
        _raise_for_retryable_status(response)
        _raise_for_telegram_status(response)
        result = self._telegram_result(response.json())
        if not isinstance(result, list):
            raise ValueError("Telegram getUpdates result must be a list")
        return result

    @retry(
        retry=retry_if_exception(_is_retryable_exception),
        wait=wait_exponential(multiplier=1, min=1, max=30),
        stop=stop_after_attempt(3),
        reraise=True,
    )
    async def _answer_callback_query(self, callback_query_id: str, text: str) -> None:
        """Acknowledge a Telegram inline-button callback."""

        response = await self._post_telegram(
            self._telegram_method_url("answerCallbackQuery"),
            json={
                "callback_query_id": callback_query_id,
                "text": text,
            },
        )
        _raise_for_retryable_status(response)
        if response.status_code == 400:
            # Telegram can expire callback acknowledgements before a valid,
            # authorized update is processed. The acknowledgement is cosmetic;
            # the scoped button decision remains authoritative.
            return
        _raise_for_telegram_status(response)
        self._telegram_result(response.json())

    @retry(
        retry=retry_if_exception(_is_retryable_exception),
        wait=wait_exponential(multiplier=1, min=1, max=30),
        stop=stop_after_attempt(3),
        reraise=True,
    )
    async def _clear_inline_keyboard(self, message: dict[str, Any]) -> None:
        """Remove inline buttons after a reviewer makes a decision."""

        chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
        chat_id = chat.get("id")
        message_id = message.get("message_id")
        if chat_id is None or message_id is None:
            return

        response = await self._post_telegram(
            self._telegram_method_url("editMessageReplyMarkup"),
            json={
                "chat_id": chat_id,
                "message_id": message_id,
                "reply_markup": {"inline_keyboard": []},
            },
        )
        _raise_for_retryable_status(response)
        if response.status_code == 400:
            # Keyboard cleanup is best-effort after the scoped decision has
            # already been authenticated and accepted locally.
            return
        _raise_for_telegram_status(response)

    async def _replace_inline_keyboard(
        self,
        message: object,
        markup: dict[str, Any],
    ) -> None:
        """Swap one keyboard for another on the message under review.

        Used to turn the review keyboard into the reason list, so the follow-up
        question lands on the same message the reviewer was already looking at.
        """

        if not isinstance(message, dict):
            return
        chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
        chat_id = chat.get("id")
        message_id = message.get("message_id")
        if chat_id is None or message_id is None:
            return

        response = await self._post_telegram(
            self._telegram_method_url("editMessageReplyMarkup"),
            json={
                "chat_id": chat_id,
                "message_id": message_id,
                "reply_markup": markup,
            },
        )
        _raise_for_retryable_status(response)
        if response.status_code == 400:
            return
        _raise_for_telegram_status(response)
        self._telegram_result(response.json())

    @retry(
        retry=retry_if_exception(_is_retryable_exception),
        wait=wait_exponential(multiplier=1, min=1, max=30),
        stop=stop_after_attempt(3),
        reraise=True,
    )
    async def _send_text(
        self,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
        reply_to_message_id: int | None = None,
        parse_mode: str | None = None,
    ) -> dict[str, Any]:
        """Send a bounded Telegram message and return its result."""

        normalized = text.strip()
        if not normalized or len(normalized) > TELEGRAM_MESSAGE_LIMIT:
            raise ValueError("Telegram message must fit the platform limit")
        payload: dict[str, Any] = {
            "chat_id": self._require_chat_id(),
            "text": normalized,
        }
        if parse_mode is not None:
            payload["parse_mode"] = parse_mode
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        if reply_to_message_id is not None:
            payload["reply_parameters"] = {"message_id": reply_to_message_id}
        response = await self._post_telegram(
            self._telegram_method_url("sendMessage"),
            json=payload,
        )
        _raise_for_retryable_status(response)
        if (
            parse_mode is not None
            and response.status_code == 400
            and _is_entity_parse_error(response)
        ):
            raise TelegramEntityError("Telegram rejected the message entities")
        _raise_for_telegram_status(response)
        result = self._telegram_result(response.json())
        if not isinstance(result, dict):
            raise ValueError("Telegram sendMessage result must be an object")
        return result

    async def _send_feedback_prompt(self, details_message_id: int | None) -> int:
        """Request a reply that Telegram ties to this exact review conversation."""

        result = await self._send_text(
            "Reply to this message with what should improve. After I record it, "
            "tap Approve or Reject on the review above.",
            reply_markup={"force_reply": True, "selective": True},
            reply_to_message_id=details_message_id,
        )
        message_id = result.get("message_id")
        if not isinstance(message_id, int):
            raise ValueError("Telegram feedback prompt is missing message_id")
        return message_id

    async def _send_feedback_acknowledgement(
        self,
        categories: list[FeedbackCategory],
    ) -> None:
        """Confirm locally recognized categories without echoing private prose."""

        labels = ", ".join(category.value.replace("_", " ") for category in categories)
        await self._send_text(
            f"Feedback recorded: {labels}. Now tap Approve or Reject on the review."
        )

    async def send_status_update(self, message: str) -> None:
        """Send a bounded pipeline status update; mock mode remains network-free."""

        if self.settings.use_mock_telegram:
            return
        await self.send_rendered(
            render_event(
                event_from_kind("info", message[:TELEGRAM_MESSAGE_LIMIT])
            )
        )

    async def send_rendered(self, rendered: RenderedMessage) -> None:
        """Send a formatted message, degrading to plain text if Telegram refuses it.

        Same reasoning as the operational alert path: our own formatting must
        never be the reason a status never arrives.
        """

        if self.settings.use_mock_telegram:
            return
        try:
            await self._send_text(
                rendered.text,
                parse_mode="HTML",
                reply_markup=rendered.reply_markup,
            )
        except TelegramEntityError:
            await self._send_text(
                rendered.plain or rendered.text,
                reply_markup=rendered.reply_markup,
            )

    @retry(
        retry=retry_if_exception(_is_retryable_exception),
        wait=wait_exponential(multiplier=1, min=1, max=30),
        stop=stop_after_attempt(3),
        reraise=True,
    )
    async def edit_review_status(
        self,
        details_message_id: int | None,
        message: str,
    ) -> None:
        """Replace the video caption and controls with a bounded status."""

        if self.settings.use_mock_telegram or details_message_id is None:
            return
        normalized = message.strip()
        if not normalized or len(normalized) > TELEGRAM_CAPTION_LIMIT:
            raise ValueError("Telegram video caption must fit the platform limit")
        response = await self._post_telegram(
            self._telegram_method_url("editMessageCaption"),
            json={
                "chat_id": self._require_chat_id(),
                "message_id": details_message_id,
                "caption": normalized,
                "reply_markup": {"inline_keyboard": []},
            },
        )
        _raise_for_retryable_status(response)
        if response.status_code == 400:
            payload = response.json()
            description = str(payload.get("description") or "").casefold()
            if "message is not modified" in description:
                # A repeated status can race with a prior successful edit. The
                # publication state remains authoritative in the checkpoint.
                return
        _raise_for_telegram_status(response)
        self._telegram_result(response.json())

    async def _post_telegram(self, url: str, **kwargs: Any) -> httpx.Response:
        """POST to Telegram while redacting token-bearing transport errors."""

        try:
            return await self._client.post(url, **kwargs)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise RetryableTelegramError(
                None,
                f"Telegram transport error: {exc.__class__.__name__}",
            ) from None

    def _telegram_method_url(self, method_name: str) -> str:
        base_url = str(self.settings.telegram_api_base_url).rstrip("/")
        return f"{base_url}/bot{self._require_bot_token()}/{method_name}"

    @asynccontextmanager
    async def _poller_lock(self) -> AsyncIterator[None]:
        """Allow only one local worker to consume this bot's getUpdates stream."""

        raw_lock_path = self.settings.telegram_poll_lock_path.expanduser()
        if raw_lock_path.is_symlink() or raw_lock_path.parent.is_symlink():
            raise ValueError("Telegram poll lock cannot be a symlink")
        ensure_dedicated_storage_directory(raw_lock_path.parent, "locks")
        lock_path = dedicated_storage_path(raw_lock_path, "locks")
        fd = open_private_file(
            lock_path,
            os.O_RDWR | os.O_CREAT,
            category="locks",
        )
        try:
            await asyncio.to_thread(fcntl.flock, fd, fcntl.LOCK_EX)
            yield
        finally:
            await asyncio.to_thread(fcntl.flock, fd, fcntl.LOCK_UN)
            os.close(fd)

    def _require_bot_token(self) -> str:
        token = secret_value(self.settings.telegram_bot_token)
        if token is None:
            raise ValueError("TELEGRAM_BOT_TOKEN is required for approval requests")
        return token

    def _require_chat_id(self) -> str:
        chat_id = secret_value(self.settings.telegram_chat_id)
        if chat_id is None:
            raise ValueError("TELEGRAM_CHAT_ID is required for approval requests")
        return chat_id

    def _callback_is_authorized(self, callback_query: dict[str, Any]) -> bool:
        """Ensure the approval came from the configured chat and reviewer."""

        message = callback_query.get("message")
        chat = message.get("chat") if isinstance(message, dict) else {}
        chat_id = chat.get("id") if isinstance(chat, dict) else None
        if str(chat_id) != self._require_chat_id():
            return False

        user = callback_query.get("from")
        user_id = user.get("id") if isinstance(user, dict) else None
        try:
            parsed_user_id = int(user_id)
        except (TypeError, ValueError):
            return False

        return parsed_user_id in self.settings.telegram_allowed_user_ids

    def _message_is_authorized(self, message: dict[str, Any]) -> bool:
        """Accept feedback only from the configured chat and reviewer identity."""

        chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
        if str(chat.get("id")) != self._require_chat_id():
            return False
        user = message.get("from") if isinstance(message.get("from"), dict) else {}
        try:
            user_id = int(user.get("id"))
        except (TypeError, ValueError):
            return False
        return user_id in self.settings.telegram_allowed_user_ids

    @staticmethod
    def _message_replies_to(message: dict[str, Any], allowed_ids: set[int]) -> bool:
        """Require feedback to be a Telegram reply to this review or its prompt."""

        if not allowed_ids:
            return False
        replied = message.get("reply_to_message")
        reply_id = replied.get("message_id") if isinstance(replied, dict) else None
        return isinstance(reply_id, int) and reply_id in allowed_ids

    @staticmethod
    def _callback_matches_details(
        message: object,
        *,
        details_message_id: int | None,
    ) -> bool:
        if details_message_id is None:
            return True
        return (
            isinstance(message, dict)
            and message.get("message_id") == details_message_id
        )

    @staticmethod
    def _merge_feedback(existing: str | None, submitted: str) -> str:
        merged = submitted if existing is None else f"{existing}\n{submitted}"
        return merged[:MAX_FEEDBACK_TEXT_LENGTH].strip()

    @staticmethod
    def _build_approval_caption(
        brief_summary: str,
        publish_target: Platform | None = None,
        *,
        is_sandbox: bool = False,
        rounds_remaining: int = 1,
        queue_enabled: bool = False,
    ) -> str:
        sandbox_tag = " [SANDBOX MOCK]" if is_sandbox else ""
        if publish_target is Platform.TIKTOK:
            target = "TikTok"
        elif publish_target is Platform.YOUTUBE_SHORTS:
            target = "YouTube Shorts"
        else:
            target = "the destination"

        suffix = (
            APPROVAL_CAPTION_SUFFIX_REVISABLE
            if rounds_remaining > 0
            else APPROVAL_CAPTION_SUFFIX
        )
        if queue_enabled:
            suffix = suffix.replace("Approve to publish", "Approve to queue")
        action = "queue" if queue_enabled else "publish"
        prefix = f"[APPROVAL] Ready to {action} for {target}{sandbox_tag}\n\nPreview: "
        summary = next(
            (
                " ".join(line.split())
                for line in brief_summary.splitlines()
                if line.strip()
            ),
            "See the exact post details below.",
        )
        if len(summary) > 180:
            summary = f"{summary[:179].rstrip()}…"
        available = TELEGRAM_CAPTION_LIMIT - len(prefix) - len(suffix)
        if available < 1:
            raise ValueError("Telegram review caption exceeds the platform limit")
        if len(summary) > available:
            # The untruncated details are delivered separately; mark the cut so
            # the reviewer never mistakes this preview for the whole post.
            summary = f"{summary[: available - 1].rstrip()}…"
        caption = f"{prefix}{summary}{suffix}"
        if len(caption) > TELEGRAM_CAPTION_LIMIT:
            raise ValueError("Telegram review caption exceeds the platform limit")
        return caption

    @staticmethod
    def _build_approval_text(
        brief_summary: str,
        rounds_remaining: int = 1,
        *,
        publication_action: str | None = None,
    ) -> str:
        reject_note = (
            "Reject will ask for a reason before the review is complete."
            if rounds_remaining > 0
            else "Reject ends this run; add feedback first if it would help."
        )
        text = (
            "[APPROVAL] Exact post details\n\n"
            f"{publication_action + chr(10) + chr(10) if publication_action else ''}"
            "Reply here or tap Add feedback on the video to describe an improvement. "
            f"{reject_note}\n\n"
            f"{brief_summary}"
        )
        if len(text) > TELEGRAM_MESSAGE_LIMIT:
            raise ValueError("approval details exceed Telegram's message limit")
        return text

    def _publication_action_summary(
        self,
        publish_target: Platform | None,
    ) -> str | None:
        if publish_target is None:
            return None
        destination = (
            "YouTube"
            if publish_target == Platform.YOUTUBE_SHORTS
            else "TikTok"
        )
        if not self.settings.candidate_queue_enabled:
            return f"Approval action: publish to {destination} immediately."
        now = datetime.now(timezone.utc)
        timezone_name = self.settings.scheduler_timezone_at(now)
        posting_start, posting_end = self.settings.scheduler_posting_window_at(now)
        start = posting_start.strftime("%H:%M")
        end = posting_end.strftime("%H:%M")
        return (
            f"Approval action: queue for {destination}; publish during the next "
            f"{start}-{end} {timezone_name} posting window."
        )

    @staticmethod
    def _telegram_result(payload: dict[str, Any]) -> Any:
        if not payload.get("ok"):
            description = payload.get("description", "Telegram API request failed")
            raise ValueError(str(description))
        return payload.get("result")


def _is_entity_parse_error(response: httpx.Response) -> bool:
    """Recognize the one 400 that resending without markup can actually fix."""

    try:
        description = str(response.json().get("description") or "")
    except ValueError:
        return False
    lowered = description.casefold()
    return "parse entities" in lowered or "unsupported start tag" in lowered


async def send_event_alert(
    event: NotificationEvent,
    *,
    settings: Settings | None = None,
    client: httpx.AsyncClient | None = None,
) -> None:
    """Send a formatted operational alert, degrading to plain text if rejected."""

    rendered = render_event(event)
    await _send_alert(
        rendered.text,
        plain=rendered.plain,
        settings=settings,
        client=client,
    )


async def send_grouped_event_alert(
    event: NotificationEvent,
    *,
    settings: Settings | None = None,
    client: httpx.AsyncClient | None = None,
    now: datetime | None = None,
) -> None:
    """Send once, then edit that message for identical alerts in the window."""

    resolved = settings or get_settings()
    if resolved.use_mock_telegram:
        return
    instant = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    try:
        store = TelegramNotificationStore(resolved)
        claim = store.claim(
            _notification_fingerprint(event),
            now=instant,
            window=timedelta(
                seconds=resolved.telegram_notification_group_window_seconds
            ),
        )
    except Exception:  # noqa: BLE001 - grouping state must never swallow an alert
        await send_event_alert(event, settings=resolved, client=client)
        return
    if claim.action is NotificationAction.SUPPRESS:
        return

    grouped_event = replace(event, occurrences=claim.occurrences)
    rendered = render_event(grouped_event)
    if claim.action is NotificationAction.EDIT and claim.message_id is not None:
        edited = await _edit_alert(
            rendered.text,
            plain=rendered.plain,
            message_id=claim.message_id,
            settings=resolved,
            client=client,
        )
        if edited:
            return
        message_id = await _send_alert(
            rendered.text,
            plain=rendered.plain,
            settings=resolved,
            client=client,
        )
        if message_id is not None:
            try:
                store.record_message(claim, message_id)
            except Exception:  # noqa: BLE001 - the alert itself was delivered
                pass
        return

    try:
        message_id = await _send_alert(
            rendered.text,
            plain=rendered.plain,
            settings=resolved,
            client=client,
        )
    except BaseException:
        try:
            store.abandon(claim)
        except Exception:  # noqa: BLE001 - preserve the Telegram failure
            pass
        raise
    if message_id is None:
        try:
            store.abandon(claim)
        except Exception:  # noqa: BLE001 - the alert itself was delivered
            pass
    else:
        try:
            store.record_message(claim, message_id)
        except Exception:  # noqa: BLE001 - the alert itself was delivered
            pass


async def send_operational_alert(
    message: str,
    *,
    kind: str = "info",
    settings: Settings | None = None,
    client: httpx.AsyncClient | None = None,
) -> None:
    """Send a bounded operational alert to the configured Telegram chat.

    Callers pass raw prose, so the text is escaped rather than trusted: an exit
    code written as "<1>" would otherwise be read as a tag and rejected.

    No-ops in mock mode so hermetic runs never touch the network.
    """

    text = message.strip() or "(empty alert)"
    rendered = render_event(event_from_kind(kind, text))
    await _send_alert(
        rendered.text,
        plain=rendered.plain,
        settings=settings,
        client=client,
    )


def _document_caption(caption: str) -> str:
    """Escape then cut, never the other way round.

    Cutting escaped text can land inside an entity, and Telegram rejects the
    whole request when it does.
    """

    return safe_slice(escape_html(caption), TELEGRAM_CAPTION_LIMIT)


async def send_document(
    path: Path,
    *,
    caption: str,
    settings: Settings | None = None,
    client: httpx.AsyncClient | None = None,
) -> None:
    """Send a file to the configured Telegram chat as a document.

    The path is resolved and checked before mock mode is consulted, so a
    missing file fails the same way in tests as it would in production
    instead of only surfacing once mock mode is off.

    No-ops in mock mode so hermetic runs never touch the network.
    """

    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"document not found: {resolved}")

    settings = settings or get_settings()
    if settings.use_mock_telegram:
        return

    bot_token = secret_value(settings.telegram_bot_token)
    chat_id = secret_value(settings.telegram_chat_id)
    if bot_token is None or chat_id is None:
        raise ValueError(
            "document uploads require TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID"
        )

    base_url = str(settings.telegram_api_base_url).rstrip("/")
    url = f"{base_url}/bot{bot_token}/sendDocument"
    owns_client = client is None
    client = client or httpx.AsyncClient(timeout=settings.request_timeout_seconds)
    try:
        with resolved.open("rb") as handle:
            response = await client.post(
                url,
                data={
                    "chat_id": chat_id,
                    "caption": _document_caption(caption),
                    "parse_mode": "HTML",
                },
                files={"document": (resolved.name, handle, "text/html")},
            )
        _raise_for_telegram_status(response)
    finally:
        if owns_client:
            await client.aclose()


async def _send_alert(
    html: str,
    *,
    plain: str,
    settings: Settings | None,
    client: httpx.AsyncClient | None,
) -> int | None:
    """Post an alert as HTML, falling back to plain text on a formatting fault.

    The fallback exists because this alert is how the operator learns the
    pipeline broke. A defect in our own formatting must not be able to turn a
    real failure into silence.
    """

    settings = settings or get_settings()
    if settings.use_mock_telegram:
        return None
    bot_token = secret_value(settings.telegram_bot_token)
    chat_id = secret_value(settings.telegram_chat_id)
    if bot_token is None or chat_id is None:
        raise ValueError(
            "operational alerts require TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID"
        )

    base_url = str(settings.telegram_api_base_url).rstrip("/")
    url = f"{base_url}/bot{bot_token}/sendMessage"
    owns_client = client is None
    client = client or httpx.AsyncClient(timeout=settings.request_timeout_seconds)
    try:
        box = await _post_alert(
            client,
            url,
            {"chat_id": chat_id, "text": html, "parse_mode": "HTML"},
        )
        if box.status_code == 400 and _is_entity_parse_error(box):
            box = await _post_alert(
                client,
                url,
                {"chat_id": chat_id, "text": plain or "(empty alert)"},
            )
        _raise_for_telegram_status(box)
        payload = box.json()
        if not payload.get("ok"):
            raise ValueError(str(payload.get("description", "Telegram alert failed")))
        result = payload.get("result")
        if isinstance(result, dict) and isinstance(result.get("message_id"), int):
            return int(result["message_id"])
        return None
    finally:
        if owns_client:
            await client.aclose()


async def _edit_alert(
    html: str,
    *,
    plain: str,
    message_id: int,
    settings: Settings,
    client: httpx.AsyncClient | None,
) -> bool:
    """Edit a grouped alert, returning false when Telegram cannot edit it."""

    bot_token = secret_value(settings.telegram_bot_token)
    chat_id = secret_value(settings.telegram_chat_id)
    if bot_token is None or chat_id is None:
        raise ValueError(
            "operational alerts require TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID"
        )
    base_url = str(settings.telegram_api_base_url).rstrip("/")
    url = f"{base_url}/bot{bot_token}/editMessageText"
    owns_client = client is None
    client = client or httpx.AsyncClient(timeout=settings.request_timeout_seconds)
    try:
        box = await _post_alert(
            client,
            url,
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "text": html,
                "parse_mode": "HTML",
            },
        )
        if box.status_code == 400 and _is_entity_parse_error(box):
            box = await _post_alert(
                client,
                url,
                {
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "text": plain or "(empty alert)",
                },
            )
        if box.status_code == 400:
            try:
                description = str(box.json().get("description") or "").casefold()
            except ValueError:
                description = ""
            if "message is not modified" in description:
                return True
            return False
        _raise_for_telegram_status(box)
        payload = box.json()
        if not payload.get("ok"):
            raise ValueError(str(payload.get("description", "Telegram edit failed")))
        return True
    finally:
        if owns_client:
            await client.aclose()


def _notification_fingerprint(event: NotificationEvent) -> str:
    """Fingerprint stable message content, excluding clocks and repeat counts."""

    payload = json.dumps(
        {
            "severity": event.severity.value,
            "title": event.title,
            "reason": event.reason,
            "video_id": event.video_id,
            "video_title": event.video_title,
            "hint": event.hint,
            "stage": event.stage,
            "impact": event.impact,
            "next_step": event.next_step,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


async def _post_alert(
    client: httpx.AsyncClient,
    url: str,
    payload: dict[str, Any],
) -> httpx.Response:
    try:
        return await client.post(url, json=payload)
    except (httpx.TimeoutException, httpx.TransportError) as exc:
        raise RetryableTelegramError(
            None, f"Telegram transport error: {exc.__class__.__name__}"
        ) from None


def default_scheduler_notifier(
    settings: Settings | None = None,
) -> Callable[[str, str], None]:
    """Build a synchronous notifier for the (sync) scheduler process."""

    resolved = settings or get_settings()

    def notify(kind: str, message: str) -> None:
        _run_to_completion(
            lambda: send_grouped_event_alert(
                event_from_kind(kind, message),
                settings=resolved,
            )
        )

    return notify


def _run_to_completion(make_coroutine: Callable[[], Any]) -> None:
    """Run a coroutine to the end from sync code, inside an event loop or not.

    The source health and performance workers call this notifier from their
    async ``main``. ``asyncio.run`` refuses a running loop, so the send raised
    instead of alerting, and the source health worker exited non-zero: the
    operator lost the alert and discovery was skipped for that cycle. Inside a
    running loop the send gets its own loop on a short-lived thread, and this
    call still blocks until it is done and re-raises what it raised.
    """

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        asyncio.run(make_coroutine())
        return
    failures: list[BaseException] = []

    def run() -> None:
        try:
            asyncio.run(make_coroutine())
        except BaseException as exc:  # noqa: BLE001 - re-raised on the caller
            failures.append(exc)

    worker = threading.Thread(target=run, name="telegram-notify", daemon=True)
    worker.start()
    worker.join()
    if failures:
        raise failures[0]
