"""Telegram approval worker that resumes a paused LangGraph thread."""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import hashlib
import json
import os
import sqlite3
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, AsyncIterator

os.environ["LANGGRAPH_STRICT_MSGPACK"] = "true"

from langgraph.types import Command

from graph import _describe_publish_failure, build_graph
from config import get_settings
from models import Platform, revision_fingerprint
from models import MAX_FEEDBACK_CATEGORIES
from services.reviewer_feedback import (
    FeedbackCategory,
    FeedbackStore,
    ReviewerFeedback,
    TelegramReviewOutcome,
    classify_feedback,
    sanitize_feedback_text,
)
from services.telegram import HumanApprovalService
from services.telegram_format import (
    NotificationEvent,
    Severity,
    render_event,
    short_render_id,
)
from services.telegram_review_registry import TelegramReviewLink, TelegramReviewRegistry
from services.audit import AuditService
from services.candidate_queue import CandidateQueue, QueuedCandidate
from services.checkpoint_security import private_sqlite_checkpointer
from services.review_second_opinion import assess_render
from services.run_budget import BudgetAmounts, BudgetExceeded, DailyCeilings, RunBudget
from services.watermark_policy import watermark_repair_policy_fingerprint
from services.watermark_quarantine import WatermarkQuarantineStore


DEFAULT_CHECKPOINT_DB = Path(".langgraph_checkpoints.sqlite")
EXIT_BUDGET_EXHAUSTED = 75
EXIT_PIPELINE_ERROR = 21
EXIT_NO_PENDING_APPROVAL = 22
EXIT_APPROVAL_TIMEOUT = 23
# Infrastructure contention, not a verdict on the candidate. The dispatcher may
# lease the same approved candidate again; publish_queue_worker mirrors this.
EXIT_TRANSIENT_ERROR = 26
_TRANSIENT_SQLITE_MARKERS = ("database is locked", "database is busy")


class NoPendingApprovalError(RuntimeError):
    """Raised when a thread has no approval interrupt ready for processing."""


def _is_transient_error(exc: BaseException) -> bool:
    """Classify store contention that an identical later attempt can survive.

    Deliberately narrow: anything else stays terminal so a genuinely broken
    candidate is never retried, and so the budget reservation remains the single
    guard against publishing the same approval twice.
    """

    if isinstance(exc, sqlite3.OperationalError):
        message = str(exc).casefold()
        return any(marker in message for marker in _TRANSIENT_SQLITE_MARKERS)
    return False


def parse_args() -> argparse.Namespace:
    """Parse approval worker CLI arguments."""

    parser = argparse.ArgumentParser(
        description="Send the pending render to Telegram and resume the graph."
    )
    parser.add_argument(
        "--thread-id",
        required=True,
        help="LangGraph thread ID printed by run_pipeline.py.",
    )
    parser.add_argument(
        "--checkpoint-db",
        default=str(DEFAULT_CHECKPOINT_DB),
        help="SQLite checkpoint path used by run_pipeline.py.",
    )
    parser.add_argument(
        "--runs-dir",
        default="runs",
        help="Directory for per-thread audit artifacts.",
    )
    parser.add_argument(
        "--if-pending",
        action="store_true",
        help="Exit cleanly with code 22 when the thread has no pending approval.",
    )
    parser.add_argument(
        "--resume-queued",
        action="store_true",
        help="Resume a previously approved candidate leased by the queue dispatcher.",
    )
    return parser.parse_args()


def _set_run_artifact_environment(runs_dir: Path) -> None:
    """Address the same run-scoped stores the parent scheduler addresses."""

    os.environ.update(
        {
            "AUDIT_RUNS_DIR": str(runs_dir),
            "PUBLISH_LEDGER_PATH": str(runs_dir / "publish_ledger.sqlite"),
            "RIGHTS_LEDGER_PATH": str(runs_dir / "rights_ledger.sqlite"),
            "QUALITY_BENCHMARK_PATH": str(runs_dir / "quality_reviews.sqlite"),
            "REVIEWER_FEEDBACK_PATH": str(runs_dir / "reviewer_feedback.sqlite"),
            "RUN_BUDGET_PATH": str(runs_dir / "run_budget.sqlite"),
            "CANDIDATE_QUEUE_PATH": str(runs_dir / "candidate_queue.sqlite"),
            "SOURCE_REGISTRY_PATH": str(runs_dir / "source_registry.sqlite"),
            "TELEGRAM_REVIEW_REGISTRY_PATH": str(
                runs_dir / "telegram_reviews.sqlite"
            ),
            "TELEGRAM_NOTIFICATION_STATE_PATH": str(
                runs_dir / "telegram_notifications.sqlite"
            ),
            "RENDER_TELEMETRY_PATH": str(runs_dir / "render_telemetry.sqlite"),
            "CREATIVE_EXPERIMENT_LEDGER_PATH": str(
                runs_dir / "creative_experiments.sqlite"
            ),
            "YOUTUBE_PERFORMANCE_LEDGER_PATH": str(
                runs_dir / "youtube_performance.sqlite"
            ),
            "SOURCE_WATERMARK_QUARANTINE_PATH": str(
                runs_dir / "watermark-quarantine.sqlite"
            ),
        }
    )


@dataclass(frozen=True)
class _ReviewRoundOutcome:
    """What one review round settled, and whether the worker is finished.

    ``exit_code`` is set only when the round is terminal by itself - a timed-out
    review, a queued candidate, an exhausted budget, a failed resume. Otherwise
    the graph has been resumed and the caller decides whether another round is
    owed.
    """

    exit_code: int | None
    approved: bool = False
    review_message_id: int | None = None
    result: dict[str, Any] | None = None
    reason: str | None = None
    budget_blocked: bool = False


def _remove_watermark_qa_previews(
    output_path: str,
    interrupt_payload: dict[str, Any],
) -> None:
    """Remove local QA contact sheets after Telegram review has settled."""

    render_parent = Path(output_path).expanduser().resolve(strict=False).parent
    for raw_path in interrupt_payload.get("watermark_qa_preview_paths", ()):
        candidate = Path(str(raw_path)).expanduser()
        try:
            if candidate.is_symlink():
                continue
            resolved = candidate.resolve(strict=True)
            if (
                resolved.parent != render_parent
                or resolved.suffix.casefold() != ".png"
                or ".watermark-qa-" not in resolved.name
            ):
                continue
            resolved.unlink()
        except OSError:
            # The review decision is durable; retention cleanup is best effort
            # and must not turn that settled decision into a failed run.
            continue


def _record_watermark_cleanup_review(
    settings: Any,
    interrupt_payload: dict[str, Any],
    review: TelegramReviewOutcome,
) -> bool:
    """Update reviewer health only for a repair the reviewer actually saw."""

    account = interrupt_payload.get("origin_account")
    if interrupt_payload.get("source_mark_resolution") != "repaired" or not account:
        return False
    try:
        store = WatermarkQuarantineStore(settings)
        fingerprint = watermark_repair_policy_fingerprint(settings)
        if FeedbackCategory.SOURCE_WATERMARK in review.categories:
            health = store.record_reviewer_report(
                str(account),
                policy_fingerprint=fingerprint,
            )
            return health.quarantined()
        if review.approved:
            store.record_reviewer_approval(
                str(account),
                policy_fingerprint=fingerprint,
            )
    except (OSError, sqlite3.Error, ValueError):
        # The review itself has already been persisted. Quarantine telemetry
        # cannot rewrite the reviewer decision or lose the feedback record.
        return False
    return False


async def _run_review_round(
    *,
    settings: Any,
    args: Any,
    audit: Any,
    app: Any,
    config: dict[str, Any],
    interrupt_payload: dict[str, Any],
    output_path: str,
    content_sha256: str,
    approval_sha256: str,
    brief_summary: str,
    publish_target: Platform,
    rounds_remaining: int = 0,
    round_index: int = 1,
) -> "_ReviewRoundOutcome":
    """Send one review, record the decision, and resume the graph with it."""

    second_opinion = await assess_render(output_path, settings)
    if second_opinion is not None:
        audit.record_event(
            thread_id=args.thread_id,
            event_type="review_second_opinion",
            stage="awaiting_approval",
            payload={
                **second_opinion.verdict.model_dump(),
                "frame_count": second_opinion.frame_count,
                "cost_usd": second_opinion.cost_usd,
                "round_index": round_index,
            },
        )
    try:
        async with HumanApprovalService(settings=settings) as approval_service:
            qa_payload = interrupt_payload.get("watermark_repair_qa")
            qa_payload = qa_payload if isinstance(qa_payload, dict) else {}
            review_session = await approval_service.send_for_publish_review(
                video_path=output_path,
                brief_summary=brief_summary,
                expected_sha256=content_sha256,
                publish_target=publish_target,
                rounds_remaining=rounds_remaining,
                alternate_source_count=max(
                    0, int(interrupt_payload.get("alternate_source_count") or 0)
                ),
                qa_preview_paths=tuple(
                    str(path)
                    for path in interrupt_payload.get(
                        "watermark_qa_preview_paths", ()
                    )
                ),
                qa_preview_sha256=tuple(
                    str(digest)
                    for digest in qa_payload.get("preview_sha256", ())
                ),
                advisory_note=(
                    second_opinion.as_note() if second_opinion is not None else None
                ),
            )
    except TimeoutError:
        audit.record_event(
            thread_id=args.thread_id,
            event_type="approval_worker_timeout",
            stage="awaiting_approval",
            payload={"interrupt": interrupt_payload},
        )
        print(
            json.dumps(
                {
                    "thread_id": args.thread_id,
                    "pending_approval": True,
                    "timed_out": True,
                },
                indent=2,
            )
        )
        return _ReviewRoundOutcome(exit_code=EXIT_APPROVAL_TIMEOUT)
    review_message_id = review_session.details_message_id
    review = review_session.outcome
    requested_approval = review.approved
    review = _reconcile_feedback_categories(review)
    approved = review.approved
    watermark_warning = _watermark_warning(review)
    feedback_record_id = _record_review_feedback(
        settings=settings,
        thread_id=args.thread_id,
        interrupt_payload=interrupt_payload,
        review=review,
    )
    watermark_cleanup_quarantined = _record_watermark_cleanup_review(
        settings,
        interrupt_payload,
        review,
    )
    if isinstance(review_message_id, int):
        TelegramReviewRegistry.from_settings(settings).register(
            TelegramReviewLink(
                message_id=review_message_id,
                thread_id=args.thread_id,
                render_id=str(interrupt_payload["render_id"]),
                content_sha256=content_sha256,
                approved=approved,
                source_platform=Platform(str(interrupt_payload["source_platform"])),
                destination_platform=Platform(
                    str(interrupt_payload["destination_platform"])
                ),
                origin_account=(
                    str(interrupt_payload["origin_account"])
                    if interrupt_payload.get("origin_account")
                    else None
                ),
                source_id=(
                    str(interrupt_payload["source_id"])
                    if interrupt_payload.get("source_id")
                    else None
                ),
            )
        )

    audit.record_event(
        thread_id=args.thread_id,
        event_type="approval_worker_decision",
        stage="approved" if approved else "rejected",
        payload={
            "approved": approved,
            "requested_approval": requested_approval,
            "watermark_warning": watermark_warning is not None,
            "feedback_record_id": feedback_record_id,
            "feedback_categories": [
                category.value for category in review.categories
            ],
            "feedback_length": len(review.feedback_text or ""),
            "watermark_cleanup_quarantined": watermark_cleanup_quarantined,
            "interrupt": interrupt_payload,
        },
    )
    _remove_watermark_qa_previews(output_path, interrupt_payload)
    if watermark_warning is not None:
        # Best effort by design: a failed warning must not hold up a decision
        # the reviewer already made.
        await _send_status_update(settings, watermark_warning)
    if approved and settings.candidate_queue_enabled:
        candidate = CandidateQueue(
            settings,
            runs_dir=Path(args.runs_dir),
        ).enqueue(
            thread_id=args.thread_id,
            source_platform=Platform(
                str(interrupt_payload["source_platform"])
            ),
            source_key=str(interrupt_payload["source_key"]),
            destination_platform=publish_target,
            render_id=str(interrupt_payload["render_id"]),
            content_sha256=content_sha256,
            approval_sha256=approval_sha256,
            checkpoint_db=Path(args.checkpoint_db),
            runs_dir=Path(args.runs_dir),
            review_message_id=(
                review_message_id
                if isinstance(review_message_id, int)
                else None
            ),
        )
        now = datetime.now(timezone.utc)
        posting_start, posting_end = settings.scheduler_posting_window_at(now)
        queued_message = (
            "[PIPELINE UPDATE] Approved and queued\n\n"
            "Next: Publication is scheduled for "
            f"{posting_start.strftime('%H:%M')}-"
            f"{posting_end.strftime('%H:%M')} "
            f"{settings.scheduler_timezone_at(now)}."
        )
        await _edit_review_status(
            settings,
            review_message_id,
            queued_message,
        )
        if isinstance(review_message_id, int):
            TelegramReviewRegistry.from_settings(settings).update_status(
                review_message_id,
                "queued",
            )
        audit.record_event(
            thread_id=args.thread_id,
            event_type="approved_candidate_queued",
            stage="approved",
            payload={
                "candidate_id": candidate.candidate_id,
                "destination_platform": publish_target.value,
            },
        )
        print(
            json.dumps(
                {
                    "thread_id": args.thread_id,
                    "approved": True,
                    "current_stage": "queued",
                    "candidate_id": candidate.candidate_id,
                    "destination_platform": publish_target.value,
                },
                indent=2,
            )
        )
        return _ReviewRoundOutcome(exit_code=0)
    try:
        _reserve_publish_attempt(
            thread_id=args.thread_id,
            content_sha256=content_sha256,
            approved=approved,
        )
    except BudgetExceeded as exc:
        audit.record_event(
            thread_id=args.thread_id,
            event_type="publish_budget_exhausted",
            stage="approved",
            payload={"resource": exc.resource},
        )
        print(
            json.dumps(
                {
                    "thread_id": args.thread_id,
                    "approved": approved,
                    "publish_budget_exhausted": True,
                },
                indent=2,
            )
        )
        await _edit_review_status(
            settings,
            review_message_id,
            "[PIPELINE UPDATE] Publishing paused\n\n"
            "Update: Your approval was saved, but today’s publication-attempt "
            "limit has been reached.\n"
            "Next: The run can continue after the daily limit resets.",
        )
        return _ReviewRoundOutcome(exit_code=EXIT_BUDGET_EXHAUSTED)

    # Charged before the resume, because resuming runs the repair and the render
    # with it. Reserving afterwards would bill a GPU that had already spent.
    # A day that cannot afford the render drops the reason instead, which makes
    # this an ordinary terminal rejection rather than a failure.
    effective_reason = review.reason
    budget_blocked = False
    if (
        not approved
        and _will_render(effective_reason)
        and not _reserve_revision_render(
            thread_id=args.thread_id, round_index=round_index
        )
    ):
        budget_blocked = True
        effective_reason = None
        audit.record_event(
            thread_id=args.thread_id,
            event_type="revision_render_budget_exhausted",
            stage="rejected",
            payload={"round": round_index},
        )

    await _edit_review_status(
        settings,
        review_message_id,
        (
            "[PIPELINE UPDATE] Publishing\n\n"
            "Update: Uploading the approved video now."
            if approved
            else (
                "[PIPELINE UPDATE] Revising\n\n"
                "Update: Rebuilding the video from your feedback."
                if effective_reason is not None
                else "[PIPELINE UPDATE] Review complete\n\nUpdate: Rejected."
            )
        ),
    )
    try:
        result = await app.ainvoke(
            Command(
                resume={
                    "approved": approved,
                    "content_sha256": content_sha256,
                    "approval_sha256": approval_sha256,
                    # The reason is what decides which repair the graph spends
                    # a render on, so it travels with the decision itself.
                    "reason": (
                        effective_reason.value
                        if effective_reason is not None
                        else None
                    ),
                    "feedback_text": review.feedback_text,
                }
            ),
            config=config,
        )
    except Exception as exc:  # noqa: BLE001 - preserve phone status on failure
        audit.record_event(
            thread_id=args.thread_id,
            event_type="approval_worker_resume_failed",
            stage="publishing" if approved else "rejected",
            payload={
                "approved": approved,
                "error_type": type(exc).__name__,
            },
        )
        await _edit_review_status(
            settings,
            review_message_id,
            (
                "[ERROR] Publishing stopped\n\n"
                "Problem: Publication status is uncertain.\n"
                "Next: Check the publish ledger before retrying; no automatic "
                "retry was started."
                if approved
                else "[PIPELINE UPDATE] Review complete\n\nUpdate: Rejected."
            ),
        )
        print(
            json.dumps(
                {
                    "thread_id": args.thread_id,
                    "approved": approved,
                    "current_stage": "failed",
                    "error_type": type(exc).__name__,
                },
                indent=2,
            )
        )
        return _ReviewRoundOutcome(exit_code=EXIT_PIPELINE_ERROR)

    return _ReviewRoundOutcome(
        exit_code=None,
        approved=approved,
        review_message_id=review_message_id,
        result=result,
        reason=effective_reason.value if effective_reason is not None else None,
        budget_blocked=budget_blocked,
    )


async def main() -> int:
    """Read the pending interrupt, request approval, and resume the graph."""

    args = parse_args()
    _set_run_artifact_environment(Path(args.runs_dir))
    get_settings.cache_clear()
    settings = get_settings()
    _bootstrap_oauth_token_store()
    config = _thread_config(args.thread_id)
    audit = AuditService(runs_dir=Path(args.runs_dir))

    async with _approval_thread_lock(Path(args.runs_dir), args.thread_id):
        async with _sqlite_checkpointer(Path(args.checkpoint_db)) as checkpointer:
            app = build_graph(checkpointer=checkpointer)
            try:
                interrupt_payload = await _pending_interrupt_payload(app, config)
            except NoPendingApprovalError:
                if not args.if_pending:
                    raise
                print(
                    json.dumps(
                        {
                            "thread_id": args.thread_id,
                            "pending_approval": False,
                        },
                        indent=2,
                    )
                )
                return EXIT_NO_PENDING_APPROVAL

            output_path = str(interrupt_payload["output_path"])
            content_sha256 = str(interrupt_payload.get("content_sha256") or "")
            if len(content_sha256) != 64:
                raise ValueError("approval interrupt payload is missing content_sha256")
            approval_sha256 = str(interrupt_payload.get("approval_sha256") or "")
            if len(approval_sha256) != 64:
                raise ValueError("approval interrupt payload is missing approval_sha256")
            brief_summary = str(interrupt_payload.get("brief_summary") or "")
            publish_target = Platform(str(interrupt_payload["destination_platform"]))

            if getattr(args, "resume_queued", False):
                return await _resume_queued_candidate(
                    app=app,
                    config=config,
                    settings=settings,
                    audit=audit,
                    thread_id=args.thread_id,
                    interrupt_payload=interrupt_payload,
                    content_sha256=content_sha256,
                    approval_sha256=approval_sha256,
                    publish_target=publish_target,
                    runs_dir=Path(args.runs_dir),
                )

            # What the reviewer was shown this round. A revision that comes back
            # matching this is not a revision, and is never sent back out.
            previous_fingerprint = revision_fingerprint(
                brief=interrupt_payload.get("brief"),
                metadata=interrupt_payload.get("metadata"),
                content_sha256=content_sha256,
            )
            for round_index in range(settings.revision_max_rounds + 1):
                round_outcome = await _run_review_round(
                    settings=settings,
                    args=args,
                    audit=audit,
                    app=app,
                    config=config,
                    interrupt_payload=interrupt_payload,
                    output_path=output_path,
                    content_sha256=content_sha256,
                    approval_sha256=approval_sha256,
                    brief_summary=brief_summary,
                    publish_target=publish_target,
                    rounds_remaining=settings.revision_max_rounds - round_index,
                    round_index=round_index + 1,
                )
                if round_outcome.exit_code is not None:
                    return round_outcome.exit_code
                approved = round_outcome.approved
                review_message_id = round_outcome.review_message_id
                result = round_outcome.result
                if approved:
                    break

                if round_outcome.budget_blocked:
                    await _send_status_update(
                        settings,
                        "The daily render ceiling is reached, so the rejection "
                        "was recorded without a revision.",
                    )
                    break

                try:
                    interrupt_payload = await _pending_interrupt_payload(app, config)
                except NoPendingApprovalError:
                    # The graph ran to the end: this rejection was terminal.
                    break

                content_sha256 = str(interrupt_payload["content_sha256"])
                approval_sha256 = str(interrupt_payload["approval_sha256"])
                fingerprint = revision_fingerprint(
                    brief=interrupt_payload.get("brief"),
                    metadata=interrupt_payload.get("metadata"),
                    content_sha256=content_sha256,
                )
                if fingerprint == previous_fingerprint:
                    # Nothing the reviewer could tell apart from what they just
                    # rejected. Resume terminally so the thread is not left
                    # waiting on a review that will never be worth sending.
                    result = await app.ainvoke(
                        Command(
                            resume={
                                "approved": False,
                                "content_sha256": content_sha256,
                                "approval_sha256": approval_sha256,
                                "reason": None,
                                "feedback_text": None,
                            }
                        ),
                        config=config,
                    )
                    audit.record_event(
                        thread_id=args.thread_id,
                        event_type="revision_produced_no_change",
                        stage="rejected",
                        payload={"round": round_index + 1},
                    )
                    await _send_status_update(
                        settings,
                        "That note could not be applied - the revision came back "
                        "unchanged, so nothing was sent and the run ended.",
                    )
                    break

                previous_fingerprint = fingerprint
                output_path = str(interrupt_payload["output_path"])
                brief_summary = str(interrupt_payload.get("brief_summary") or "")
            result = round_outcome.result

    current_stage = _stage_value(result.get("current_stage"))
    audit.record_event(
        thread_id=args.thread_id,
        event_type="pipeline_completed",
        stage=current_stage,
        payload={"approved": approved},
        state=result,
    )
    drafted = _delivered_only_to_drafts(result)
    await _edit_review_status(
        settings,
        review_message_id,
        _review_status_message(
            approved=approved, current_stage=current_stage, drafted=drafted
        ),
    )
    if isinstance(review_message_id, int):
        TelegramReviewRegistry.from_settings(settings).update_status(
            review_message_id,
            "drafted"
            if current_stage == "published" and drafted
            else "published"
            if current_stage == "published"
            else "rejected"
            if not approved
            else "failed",
        )
    await _send_status_event(
        settings,
        _completion_status_event(
            result,
            approved=approved,
            current_stage=current_stage,
            render_id=str(interrupt_payload.get("render_id") or ""),
        ),
    )

    print(
        json.dumps(
            {
                "thread_id": args.thread_id,
                "approved": approved,
                "current_stage": current_stage,
                "published_urls": _json_safe(result.get("published_urls", {})),
                "publication_results": _json_safe(
                    result.get("publication_results", {})
                ),
            },
            indent=2,
            default=str,
        )
    )
    if approved and current_stage == "failed":
        return EXIT_PIPELINE_ERROR
    return 0


async def _resume_queued_candidate(
    *,
    app: Any,
    config: dict[str, Any],
    settings: Any,
    audit: AuditService,
    thread_id: str,
    interrupt_payload: dict[str, Any],
    content_sha256: str,
    approval_sha256: str,
    publish_target: Platform,
    runs_dir: Path,
) -> int:
    """Resume one dispatcher-leased approval without asking the reviewer again."""

    queue = CandidateQueue(settings, runs_dir=runs_dir)
    candidate = queue.get_for_thread(thread_id)
    if candidate is None or candidate.state != "publishing":
        raise RuntimeError("queued candidate is not leased for publication")
    _validate_queued_candidate(
        candidate,
        interrupt_payload=interrupt_payload,
        content_sha256=content_sha256,
        approval_sha256=approval_sha256,
        publish_target=publish_target,
    )
    try:
        _reserve_publish_attempt(
            thread_id=thread_id,
            content_sha256=content_sha256,
            approved=True,
        )
    except Exception as exc:
        if _is_transient_error(exc):
            return _defer_queued_candidate(
                audit,
                thread_id=thread_id,
                candidate_id=candidate.candidate_id,
                stage="approved",
                exc=exc,
            )
        queue.mark_failed(candidate.candidate_id, type(exc).__name__)
        raise

    await _edit_review_status(
        settings,
        candidate.review_message_id,
        "[PIPELINE UPDATE] Publishing\n\n"
        "Update: Uploading the approved queued video now.",
    )
    try:
        result = await app.ainvoke(
            Command(
                resume={
                    "approved": True,
                    "content_sha256": content_sha256,
                    "approval_sha256": approval_sha256,
                }
            ),
            config=config,
        )
    except Exception as exc:  # noqa: BLE001 - queue must record a terminal lease state
        if _is_transient_error(exc):
            return _defer_queued_candidate(
                audit,
                thread_id=thread_id,
                candidate_id=candidate.candidate_id,
                stage="publishing",
                exc=exc,
            )
        detail = _describe_publish_failure(exc)
        queue.mark_failed(candidate.candidate_id, detail)
        audit.record_event(
            thread_id=thread_id,
            event_type="queued_publication_failed",
            stage="publishing",
            payload={
                "candidate_id": candidate.candidate_id,
                "error_type": type(exc).__name__,
                # The provider's status and error code are what distinguish an
                # expired token from a rejected upload after the fact.
                "error_detail": detail,
            },
        )
        await _edit_review_status(
            settings,
            candidate.review_message_id,
            "[ERROR] Publishing stopped\n\n"
            "Problem: Publication status is uncertain.\n"
            "Next: Check the publication ledger before retrying.",
        )
        return EXIT_PIPELINE_ERROR

    current_stage = _stage_value(result.get("current_stage"))
    drafted = current_stage == "published" and _delivered_only_to_drafts(result)
    if current_stage == "published":
        if drafted:
            queue.mark_drafted(candidate.candidate_id)
        else:
            queue.mark_published(candidate.candidate_id)
    else:
        queue.mark_failed(candidate.candidate_id, f"stage_{current_stage or 'unknown'}")
    if isinstance(candidate.review_message_id, int):
        TelegramReviewRegistry.from_settings(settings).update_status(
            candidate.review_message_id,
            "drafted"
            if drafted
            else "published"
            if current_stage == "published"
            else "failed",
        )
    audit.record_event(
        thread_id=thread_id,
        event_type="queued_publication_completed",
        stage=current_stage,
        payload={
            "candidate_id": candidate.candidate_id,
            "destination_platform": publish_target.value,
        },
        state=result,
    )
    await _edit_review_status(
        settings,
        candidate.review_message_id,
        _review_status_message(
            approved=True, current_stage=current_stage, drafted=drafted
        ),
    )
    await _send_status_event(
        settings,
        _completion_status_event(
            result,
            approved=True,
            current_stage=current_stage,
            render_id=str(interrupt_payload.get("render_id") or ""),
        ),
    )
    print(
        json.dumps(
            {
                "thread_id": thread_id,
                "approved": True,
                "current_stage": current_stage,
                "candidate_id": candidate.candidate_id,
                "published_urls": _json_safe(result.get("published_urls", {})),
                "publication_results": _json_safe(
                    result.get("publication_results", {})
                ),
            },
            indent=2,
            default=str,
        )
    )
    return 0 if current_stage == "published" else EXIT_PIPELINE_ERROR


def _defer_queued_candidate(
    audit: AuditService,
    *,
    thread_id: str,
    candidate_id: str,
    stage: str,
    exc: BaseException,
) -> int:
    """Leave an approved lease intact so the dispatcher can try it again."""

    audit.record_event(
        thread_id=thread_id,
        event_type="queued_publication_deferred",
        stage=stage,
        payload={
            "candidate_id": candidate_id,
            "error_type": type(exc).__name__,
        },
    )
    print(
        json.dumps(
            {
                "thread_id": thread_id,
                "candidate_id": candidate_id,
                "transient_error": type(exc).__name__,
            },
            indent=2,
        )
    )
    return EXIT_TRANSIENT_ERROR


def _validate_queued_candidate(
    candidate: QueuedCandidate,
    *,
    interrupt_payload: dict[str, Any],
    content_sha256: str,
    approval_sha256: str,
    publish_target: Platform,
) -> None:
    """Fail closed if the paused checkpoint differs from the approved queue row."""

    if candidate.destination_platform != publish_target:
        raise ValueError("queued destination does not match the approval checkpoint")
    if candidate.source_platform != Platform(str(interrupt_payload["source_platform"])):
        raise ValueError("queued source platform does not match the approval checkpoint")
    if candidate.source_key != str(interrupt_payload.get("source_key") or ""):
        raise ValueError("queued source identity does not match the approval checkpoint")
    if candidate.render_id != str(interrupt_payload.get("render_id") or ""):
        raise ValueError("queued render does not match the approval checkpoint")
    if candidate.content_sha256 != content_sha256:
        raise ValueError("queued content digest does not match the approval checkpoint")
    if candidate.approval_sha256 != approval_sha256:
        raise ValueError("queued approval digest does not match the approval checkpoint")


def _reconcile_feedback_categories(
    review: TelegramReviewOutcome,
) -> TelegramReviewOutcome:
    """Read the note's categories from its text without touching the decision.

    This used to flip an approval to a rejection whenever the note mentioned a
    source watermark, on the theory that publishing another creator's branding
    is worse than discarding one video. The classifier cannot carry that
    weight: it matches the bare word, so "it was acceptable to crop it to hide
    the watermark but usually we shouldn't" - a rule for next time, written
    while approving this one - read as a defect report and silently threw the
    finished video away. An explicit Approve press is the reviewer's decision
    and is left alone; the risk is surfaced by ``_watermark_warning`` instead,
    and the category is still recorded so the standing preference keeps
    learning from it.
    """

    # Capped here because model_copy skips validation: an effusive note can
    # match more patterns than ReviewerFeedback.categories accepts, and the
    # overflow would only surface as a ValidationError after the reviewer
    # already decided.
    categories = (
        classify_feedback(review.feedback_text)[:MAX_FEEDBACK_CATEGORIES]
        if review.feedback_text
        else list(review.categories)
    )
    if review.reason is not None:
        # The picked reason is authoritative - see TelegramReviewOutcome.reason.
        # It reached the revision all along but never the record, because this
        # read the text and nothing else: a Reject with a reason and no note
        # stored an empty category list, so the standing preference never
        # counted it. First in the list, because the reason a render is spent
        # on should be the one the reviewer actually named.
        categories = [
            review.reason,
            *(category for category in categories if category != review.reason),
        ][:MAX_FEEDBACK_CATEGORIES]
    if categories != list(review.categories):
        return review.model_copy(update={"categories": categories})
    return review


def _watermark_warning(review: TelegramReviewOutcome) -> str | None:
    """Name the rights risk on an approval that reported source branding.

    A warning rather than a veto: the reviewer keeps the call, but an approval
    that publishes someone else's mark should never do so silently.
    """

    if not review.approved:
        return None
    if FeedbackCategory.SOURCE_WATERMARK not in review.categories:
        return None
    return (
        "Published as approved, but your note mentioned a source watermark. "
        "Check the posted video: another creator's branding must not be "
        "cropped, covered, or left visible."
    )


def _record_review_feedback(
    *,
    settings: Any,
    thread_id: str,
    interrupt_payload: dict[str, Any],
    review: TelegramReviewOutcome,
) -> int:
    """Persist the review before any approved graph can resume publishing."""

    render_id = str(interrupt_payload.get("render_id") or "")
    content_sha256 = str(interrupt_payload.get("content_sha256") or "")
    if not render_id:
        raise ValueError("approval interrupt payload is missing render_id")
    feedback = ReviewerFeedback(
        thread_id=thread_id,
        render_id=render_id,
        content_sha256=content_sha256,
        approved=review.approved,
        feedback_text=review.feedback_text,
        categories=review.categories,
        reason=review.reason,
        source_platform=Platform(str(interrupt_payload["source_platform"])),
        destination_platform=Platform(
            str(interrupt_payload["destination_platform"])
        ),
        origin_account=(
            str(interrupt_payload["origin_account"])
            if interrupt_payload.get("origin_account")
            else None
        ),
        source_id=(
            str(interrupt_payload["source_id"])
            if interrupt_payload.get("source_id")
            else None
        ),
    )
    return FeedbackStore.from_settings(settings).record(feedback)


async def _send_status_update(settings: Any, message: str) -> bool:
    """Best-effort phone update that can never invalidate completed publication."""

    try:
        async with HumanApprovalService(settings=settings) as service:
            await service.send_status_update(message)
    except Exception:  # noqa: BLE001 - notification failure is intentionally non-fatal
        return False
    return True


async def _send_status_event(settings: Any, event: NotificationEvent) -> bool:
    """Same best-effort contract as above, for an update that has real fields."""

    try:
        async with HumanApprovalService(settings=settings) as service:
            await service.send_rendered(render_event(event))
    except Exception:  # noqa: BLE001 - notification failure is intentionally non-fatal
        return False
    return True


async def _edit_review_status(
    settings: Any,
    details_message_id: int | None,
    message: str,
) -> bool:
    """Best-effort in-place status update for the exact reviewed post."""

    try:
        async with HumanApprovalService(settings=settings) as service:
            await service.edit_review_status(details_message_id, message)
    except Exception:  # noqa: BLE001 - notification failure cannot change state
        return False
    return True


def _delivered_only_to_drafts(result: dict[str, Any]) -> bool:
    """Whether every destination this run reached took the video as a draft.

    A draft finishes at stage 'published' exactly like a post does, so the
    stage cannot distinguish them and the publication result has to be read.
    Requiring *every* destination to be a draft keeps a mixed run - one real
    post, one draft - reported as the publication it partly is.
    """

    results = result.get("publication_results") or {}
    if not isinstance(results, dict) or not results:
        return False
    states = [
        (entry or {}).get("state") if isinstance(entry, dict) else None
        for entry in results.values()
    ]
    return all(state == "drafted" for state in states)


def _review_status_message(
    *,
    approved: bool,
    current_stage: str,
    drafted: bool = False,
) -> str:
    """Return the final compact status shown on the review message."""

    if not approved:
        return (
            "[PIPELINE UPDATE] Review complete\n\n"
            "Update: Rejected. Feedback was saved and nothing was published."
        )
    if current_stage == "published":
        if drafted:
            return (
                "[PIPELINE UPDATE] Upload complete\n\n"
                "Update: The video is waiting in your TikTok Inbox.\n"
                "Next: Tap the TikTok notification to finish the post; it is "
                "not under Drafts."
            )
        return (
            "[PIPELINE UPDATE] Run complete\n\n"
            "Update: Published successfully."
        )
    if current_stage == "failed":
        return (
            "[ERROR] Publishing stopped\n\n"
            "Problem: Publication status is uncertain.\n"
            "Next: Check the publish ledger before retrying; no automatic retry "
            "was started."
        )
    return (
        "[PIPELINE UPDATE] Run stopped\n\n"
        f"Update: The pipeline stopped at {current_stage or 'an unknown stage'}."
    )


def _completion_status_event(
    result: dict[str, Any],
    *,
    approved: bool,
    current_stage: str,
    render_id: str = "",
) -> NotificationEvent:
    """Build the completion update as fields, so it renders labeled and short.

    The video is named wherever a render id exists, because the first thing the
    operator needs is which video this is about; a failure also carries the
    command that acts on it.
    """

    video_id = short_render_id(render_id) if render_id else None

    if not approved:
        # A rejection is the reviewer working as intended, not an incident.
        return NotificationEvent(
            title="Rejected",
            severity=Severity.INFO,
            reason="Feedback saved, nothing was published.",
            video_id=video_id,
        )
    if current_stage == "published":
        published_urls = result.get("published_urls") or {}
        if isinstance(published_urls, dict) and published_urls:
            endpoints = ", ".join(
                sanitize_feedback_text(str(url), max_length=500)
                for url in published_urls.values()
            )
            return NotificationEvent(
                title="Published",
                severity=Severity.SUCCESS,
                reason=endpoints,
                video_id=video_id,
            )
        return NotificationEvent(
            title="Published",
            severity=Severity.SUCCESS,
            reason="The destination accepted the post.",
            video_id=video_id,
        )
    if current_stage == "failed":
        return NotificationEvent(
            title="Publish failed",
            severity=Severity.FAILURE,
            reason="Approved, but the pipeline stopped before publication.",
            video_id=video_id,
            hint=f"/status {video_id}" if video_id else None,
        )
    return NotificationEvent(
        title="Review complete",
        severity=Severity.INFO,
        reason=f"Stopped at stage: {current_stage or 'unknown'}.",
        video_id=video_id,
    )


def _will_render(reason: FeedbackCategory | None) -> bool:
    """Whether a reason's repair rebuilds the video, and so costs a render.

    Bad metadata regenerates text against the render that already exists, so it
    never touches the GPU. Charging it a render would misreport the day.
    """

    return reason in {FeedbackCategory.TOO_LONG, FeedbackCategory.SOURCE_WATERMARK}


def _reserve_revision_render(*, thread_id: str, round_index: int) -> bool:
    """Consume one render from the daily ceiling for a revision round.

    A run reserves a single render before it starts. Revisions add more inside
    that same run, so without this they would render off the books and the
    ceiling would stop meaning anything. Returns False when the day is spent,
    which the caller turns into a plain terminal rejection rather than a fault.

    The reservation id is derived from the thread and the round, so a retried
    round settles onto the same reservation instead of buying a second render.
    """

    settings = get_settings()
    if not settings.run_budget_enabled:
        return True
    budget = RunBudget(
        settings.run_budget_path,
        DailyCeilings(
            scraper_usd=Decimal(str(settings.run_budget_max_daily_scraper_usd)),
            scraper_runs=settings.run_budget_max_daily_scraper_runs,
            renders=settings.run_budget_max_daily_renders,
            publish_attempts=settings.run_budget_max_daily_publish_attempts,
        ),
    )
    # Keyed on the video, not the round. REVISION_MAX_ROUNDS already bounds how
    # many times one video may be rebuilt, so charging each round was a second
    # guard on a guarded thing, and the capacity came out of new candidates: a
    # video reworked twice cost three renders of the day. Every round of one
    # video now settles onto the same reservation, and round_index stays in the
    # signature because callers pass it and it reads at the call site.
    reservation_id = "revision-" + hashlib.sha256(
        thread_id.encode("utf-8")
    ).hexdigest()
    existing = budget.reservation(reservation_id)
    if existing is not None:
        return existing.state != "released"
    try:
        reservation = budget.reserve(
            BudgetAmounts(renders=1), reservation_id=reservation_id
        )
    except BudgetExceeded:
        return False
    budget.commit(reservation.reservation_id)
    return True


def _reserve_publish_attempt(
    *,
    thread_id: str,
    content_sha256: str,
    approved: bool,
) -> None:
    """Atomically consume one live publication attempt before graph resume."""

    settings = get_settings()
    if (
        not approved
        or not settings.run_budget_enabled
        or settings.use_mock_publisher
    ):
        return
    budget = RunBudget(
        settings.run_budget_path,
        DailyCeilings(
            scraper_usd=Decimal(str(settings.run_budget_max_daily_scraper_usd)),
            scraper_runs=settings.run_budget_max_daily_scraper_runs,
            renders=settings.run_budget_max_daily_renders,
            publish_attempts=settings.run_budget_max_daily_publish_attempts,
        ),
    )
    reservation_id = "publish-" + hashlib.sha256(
        f"{thread_id}:{content_sha256}".encode("utf-8")
    ).hexdigest()
    existing = budget.reservation(reservation_id)
    if existing is not None:
        if existing.state == "committed":
            raise RuntimeError("this approved publication attempt was already consumed")
        if existing.state == "released":
            raise RuntimeError("this approved publication attempt was previously released")
    reservation = budget.reserve(
        BudgetAmounts(publish_attempts=1),
        reservation_id=reservation_id,
    )
    budget.commit(reservation.reservation_id)


@asynccontextmanager
async def _approval_thread_lock(
    runs_dir: Path,
    thread_id: str,
) -> AsyncIterator[None]:
    """Serialize checkpoint read, Telegram decision, and resume for one thread."""

    raw_root = runs_dir.expanduser()
    if raw_root.is_symlink():
        raise ValueError("approval lock directory must not be a symlink")
    root = raw_root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    lock_root = root / ".locks"
    lock_root.mkdir(mode=0o700, exist_ok=True)
    lock_root.chmod(0o700)
    lock_name = hashlib.sha256(thread_id.encode("utf-8")).hexdigest() + ".approval.lock"
    flags = os.O_RDWR | os.O_CREAT
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(lock_root / lock_name, flags, 0o600)
    try:
        await asyncio.to_thread(fcntl.flock, fd, fcntl.LOCK_EX)
        yield
    finally:
        await asyncio.to_thread(fcntl.flock, fd, fcntl.LOCK_UN)
        os.close(fd)


def _bootstrap_oauth_token_store() -> None:
    """Seed the private OAuth token store from env once, without logging secrets."""
    settings = get_settings()
    if not settings.oauth_refresh_enabled or settings.use_mock_publisher:
        return
    from services.oauth_tokens import (
        OAuthTokenStore,
        bootstrap_tokens_from_environment,
    )
    bootstrap_tokens_from_environment(OAuthTokenStore(settings.oauth_token_store_path))


@asynccontextmanager
async def _sqlite_checkpointer(checkpoint_db: Path) -> AsyncIterator[Any]:
    """Create a persistent async SQLite checkpointer for cross-process resume."""

    if os.environ.get("LANGGRAPH_STRICT_MSGPACK") != "true":
        raise RuntimeError("strict LangGraph checkpoint deserialization is required")
    async with private_sqlite_checkpointer(checkpoint_db) as checkpointer:
        yield checkpointer


async def _pending_interrupt_payload(app: Any, config: dict[str, Any]) -> dict[str, Any]:
    """Return the JSON-safe payload from the paused human approval interrupt."""

    if hasattr(app, "aget_state"):
        snapshot = await app.aget_state(config)
    else:
        snapshot = app.get_state(config)

    interrupts = getattr(snapshot, "interrupts", None) or ()
    if not interrupts:
        raise NoPendingApprovalError(
            "no pending interrupt found for this thread_id"
        )

    interrupt = interrupts[0]
    payload = getattr(interrupt, "value", interrupt)
    if not isinstance(payload, dict):
        raise ValueError("approval interrupt payload must be a dictionary")
    if "output_path" not in payload:
        if "url" in payload:
            raise ValueError(
                "stale approval interrupt from a pre-migration render (has 'url', not "
                "'output_path'); complete or discard that thread and re-run the pipeline"
            )
        raise ValueError("approval interrupt payload is missing output_path")
    if "content_sha256" not in payload:
        raise ValueError("approval interrupt payload is missing content_sha256")
    return payload


def _thread_config(thread_id: str) -> dict[str, dict[str, str]]:
    return {"configurable": {"thread_id": thread_id}}


def _json_safe(value: Any) -> Any:
    """Convert common Pydantic and enum values for CLI JSON output."""

    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    if isinstance(value, tuple):
        return [_json_safe(item) for item in value]
    return value


def _stage_value(value: Any) -> str:
    """Return a stable stage string for enum and serialized graph outputs."""

    enum_value = getattr(value, "value", None)
    return str(enum_value if enum_value is not None else value or "")


def run() -> int:
    """Report store contention as retryable instead of as a terminal traceback."""

    try:
        return asyncio.run(main())
    except Exception as exc:  # noqa: BLE001 - only re-labels an already-fatal error
        if not _is_transient_error(exc):
            raise
        print(
            f"approval worker hit transient storage contention ({type(exc).__name__})",
            file=sys.stderr,
        )
        return EXIT_TRANSIENT_ERROR


if __name__ == "__main__":
    raise SystemExit(run())
