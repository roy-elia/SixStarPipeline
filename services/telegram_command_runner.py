"""Turn a parsed Telegram command into a reply and, where needed, a record.

The split this module keeps: commands that only read state are answered here and
now; commands that would publish, discard, or spend money are written to the
request store and answered with what the operator still has to do. Nothing here
publishes, and nothing here starts a paid cycle.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

from config import Settings
from models import Platform
from services.candidate_queue import CandidateQueue
from services.performance_review import PerformanceReviewStore
from services.publish_ledger import PublishLedger
from services.telegram_commands import (
    HELP_TEXT,
    ActionInstruction,
    AmbiguousCommand,
    CommandAction,
    RecognizedCommand,
    parse_command,
)
from services.telegram_format import (
    RenderedMessage,
    render_text,
    short_render_id,
)
from services.telegram_review_registry import TelegramReviewLink, TelegramReviewRegistry
from services.weekly_digest import build_digest


#: Outstanding requests worth naming before the list stops being readable.
MAX_LISTED_REQUESTS = 5
_BULLET = " · "

_READ_ONLY = {
    CommandAction.HELP,
    CommandAction.WEEKLY_REPORT,
    CommandAction.PIPELINE_STATUS,
    CommandAction.ACTION_CENTER,
}


def respond_to_command(
    text: str,
    *,
    registry: TelegramReviewRegistry,
    ledger: PublishLedger,
    destination_platform: Platform,
    reply_to_message_id: int | None = None,
    now: datetime | None = None,
    settings: Settings | None = None,
) -> RenderedMessage | None:
    """Answer a command, or return None when the text is not one.

    Returning None is what keeps ordinary review prose flowing to the existing
    feedback store untouched.
    """

    parsed = parse_command(
        text,
        reply_video_id=_video_from_reply(registry, reply_to_message_id),
    )
    if parsed is None:
        return None
    if isinstance(parsed, AmbiguousCommand):
        return render_text(parsed.reason)

    assert isinstance(parsed, RecognizedCommand)
    instruction = parsed.instruction

    if instruction.action is CommandAction.HELP:
        return render_text(HELP_TEXT)
    if instruction.action is CommandAction.WEEKLY_REPORT:
        # One weekly message, not two. The digest already carries throughput,
        # retention and niche patterns; reliability joins it as a section rather
        # than arriving as a second report the reader has to reconcile.
        return render_text(
            build_digest(
                settings,
                now=now,
                review_registry=registry,
                publish_ledger=ledger,
            ).as_message()
        )
    if instruction.action is CommandAction.PIPELINE_STATUS:
        return _status(registry, instruction)
    if instruction.action is CommandAction.ACTION_CENTER:
        return _action_center(registry, now=now)
    if instruction.action in {
        CommandAction.PROPOSALS,
        CommandAction.PROPOSAL_DECISION,
    }:
        return _performance_proposals(instruction, settings=settings, now=now)
    if instruction.action in {
        CommandAction.TIKTOK_PUBLISHED,
        CommandAction.TIKTOK_FAILED,
    }:
        return _reconcile_tiktok_handoff(
            registry,
            ledger,
            instruction,
            settings=settings,
        )
    return _record(registry, instruction)


def _performance_proposals(
    instruction: ActionInstruction,
    *,
    settings: Settings | None,
    now: datetime | None,
) -> RenderedMessage:
    """List or decide performance review proposals; a decision is only recorded."""

    if settings is None or not settings.performance_review_enabled:
        return render_text("The performance review is not enabled.")
    store = PerformanceReviewStore(settings=settings)
    if instruction.action is CommandAction.PROPOSAL_DECISION:
        assert instruction.proposal_id is not None and instruction.decision is not None
        status = {"approve": "approved", "reject": "rejected", "defer": "deferred"}[
            instruction.decision
        ]
        if not store.decide(instruction.proposal_id, status, now=now):  # type: ignore[arg-type]
            return render_text(
                f"No undecided proposal #{instruction.proposal_id}. "
                "Send /proposals to see what is waiting."
            )
        return render_text(
            f"Proposal #{instruction.proposal_id} {status}. "
            "Recorded only; nothing was changed."
        )
    review = store.latest(
        derived_allowed=settings.youtube_derived_metrics_compliance_accepted
    )
    waiting = [
        item
        for item in (review.proposals if review else ())
        if item.status in {"pending", "deferred"}
    ]
    if not waiting:
        return render_text("No proposals are waiting for a decision.")
    lines = ["Proposals waiting for you:"]
    for item in waiting:
        lines.append(
            f"#{item.id} [{item.kind}] {item.change} "
            f"(measure over {item.minimum_posts}+ posts; {item.status})"
        )
    lines.append("Reply /proposal <number> approve, reject or defer.")
    return render_text("\n".join(lines))


def _video_from_reply(
    registry: TelegramReviewRegistry,
    reply_to_message_id: int | None,
) -> str | None:
    """Let replying to a review stand in for typing its id."""

    if reply_to_message_id is None:
        return None
    link = registry.get(reply_to_message_id)
    return None if link is None else short_render_id(link.render_id)


def _status(
    registry: TelegramReviewRegistry,
    instruction: ActionInstruction,
) -> RenderedMessage:
    if instruction.video_id is None:
        return _queue_status(registry)
    resolved = _resolve(registry, instruction.video_id)
    if isinstance(resolved, RenderedMessage):
        return resolved
    return render_text(f"ℹ️ {instruction.video_id} — {resolved.status}")


def _queue_status(registry: TelegramReviewRegistry) -> RenderedMessage:
    counts = {
        status: count
        for status, count in sorted(registry.status_counts().items())
        if count
    }
    lines = []
    if counts:
        body = " · ".join(f"{status}: {count}" for status, count in counts.items())
        lines.append(f"ℹ️ Reviews — {body}")
    else:
        lines.append("ℹ️ No reviews on record yet.")
    lines.extend(_waiting_lines(registry))
    return render_text("\n".join(lines))


def _callback_render_reference(render_id: str) -> str:
    """Fit a discriminating render suffix inside Telegram's callback budget."""

    tail = render_id.rsplit("-", 1)[-1] or render_id
    return tail[:24]


def _waiting_lines(registry: TelegramReviewRegistry) -> list[str]:
    """Name the requests still waiting on a button.

    A recorded /retry that nothing ever surfaces is a black hole rather than a
    queue: the operator typed it, got told to confirm, and then had no way to
    see what was outstanding.
    """

    pending = [
        row
        for row in registry.pending_requests()
        if str(row.get("action") or "") != "search_videos"
    ]
    if not pending:
        return []
    lines = ["Waiting on you:"]
    lines.extend(
        f"{_BULLET}{str(row['action']).split('_', 1)[0]} {row['video_id'] or ''}".rstrip()
        for row in pending[:MAX_LISTED_REQUESTS]
    )
    remaining = len(pending) - MAX_LISTED_REQUESTS
    if remaining > 0:
        lines.append(f"+{remaining} more")
    return lines


def _action_center(
    registry: TelegramReviewRegistry,
    *,
    now: datetime | None,
) -> RenderedMessage:
    """List only reviews and TikTok handoffs that still need the operator."""

    instant = now or datetime.now(timezone.utc)
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    links = registry.attention_links(limit=10)
    if not links:
        return render_text("No review or TikTok Inbox actions are waiting.")
    lines = ["Action center:"]
    for link in links:
        age_seconds = max(
            0.0,
            (
                instant.astimezone(timezone.utc)
                - link.created_at.astimezone(timezone.utc)
            ).total_seconds(),
        )
        age = (
            f"{max(1, int(age_seconds // 86400))}d"
            if age_seconds >= 86400
            else f"{max(1, int(age_seconds // 3600))}h"
        )
        action = "finish in TikTok Inbox" if link.status == "drafted" else "review"
        lines.append(f"{_BULLET}{short_render_id(link.render_id)} — {action}, {age} old")
    if len(links) == 10:
        lines.append("Send /status for totals.")
    rendered = render_text("\n".join(lines))
    draft_links = [link for link in links if link.status == "drafted"][:5]
    if not draft_links:
        return rendered
    rows: list[list[dict[str, str]]] = []
    for link in draft_links:
        reference = _callback_render_reference(link.render_id)
        rows.append(
            [
                {
                    "text": f"Published {short_render_id(link.render_id)}",
                    "callback_data": f"tiktok_published:{reference}",
                },
                {
                    "text": f"Failed {short_render_id(link.render_id)}",
                    "callback_data": f"tiktok_failed:{reference}",
                },
            ]
        )
    return replace(rendered, reply_markup={"inline_keyboard": rows})


def _reconcile_tiktok_handoff(
    registry: TelegramReviewRegistry,
    ledger: PublishLedger,
    instruction: ActionInstruction,
    *,
    settings: Settings | None,
) -> RenderedMessage:
    """Apply the creator's explicit account of a manual TikTok handoff."""

    reference = instruction.video_id or ""
    matches = ledger.drafted_publications_by_render_reference(reference)
    if not matches:
        return render_text(f"No pending TikTok Inbox handoff matches {reference}.")
    if len(matches) > 1:
        return render_text(
            f"{len(matches)} TikTok handoffs match {reference}. Use more characters."
        )
    record = matches[0]
    thread_id = str(record.get("thread_id") or "")
    render_id = str(record.get("render_id") or "")
    published = instruction.action is CommandAction.TIKTOK_PUBLISHED
    if not ledger.record_operator_draft_outcome(
        thread_id=thread_id,
        render_id=render_id,
        published=published,
    ):
        return render_text("That TikTok handoff changed before it could be reconciled.")
    queue = CandidateQueue(settings or ledger.settings)
    if published:
        queue.mark_inbox_published(thread_id)
    else:
        queue.mark_inbox_failed(thread_id, "operator_confirmed_not_published")
    review_matches = registry.links_by_render_reference(render_id)
    if len(review_matches) == 1:
        registry.update_status(
            review_matches[0].message_id,
            "published" if published else "failed",
        )
    outcome = "published" if published else "failed"
    return render_text(
        f"TikTok handoff {short_render_id(render_id)} recorded as {outcome}."
    )


def _record(
    registry: TelegramReviewRegistry,
    instruction: ActionInstruction,
) -> RenderedMessage:
    """Write down what was asked for, and say what still has to happen."""

    if instruction.action is CommandAction.SEARCH_VIDEOS:
        registry.record_request(instruction.as_dict())
        scope = f" for “{instruction.query}”" if instruction.query else ""
        return render_text(
            f"🔍 Search{scope} queued. It starts on the next scheduled cycle, "
            "inside the usual budget limits."
        )

    resolved = _resolve(registry, instruction.video_id or "")
    if isinstance(resolved, RenderedMessage):
        return resolved
    registry.record_request(instruction.as_dict())
    verb = instruction.action.value.split("_", 1)[0]
    return render_text(
        f"📝 Noted: {verb} {instruction.video_id}. "
        "Confirm with the button on that video — typing it is not enough to publish."
    )


def _resolve(
    registry: TelegramReviewRegistry,
    reference: str,
) -> TelegramReviewLink | RenderedMessage:
    """Resolve a short handle, or explain why it could not be resolved.

    Two matches is a question, never a coin flip: acting on the wrong video is
    worse than asking which one was meant.
    """

    matches = registry.links_by_render_reference(reference)
    if not matches:
        return render_text(f"❓ No video matches {reference}.")
    if len(matches) > 1:
        return render_text(
            f"❓ {len(matches)} videos match {reference}. Use more characters."
        )
    return matches[0]
