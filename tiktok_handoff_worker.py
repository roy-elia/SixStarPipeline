"""Reconcile TikTok Inbox uploads with their eventual provider outcome."""

from __future__ import annotations

import argparse
import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Sequence

from config import Settings, get_settings
from models import PipelineStage
from services.audit import AuditService
from services.candidate_queue import CandidateQueue
from services.publish_ledger import PublishLedger
from services.publisher import TikTokPublisher
from services.telegram import send_operational_alert
from services.telegram_format import short_render_id


async def reconcile_handoffs(
    settings: Settings,
    *,
    runs_dir: Path,
    limit: int = 100,
    publisher: Any | None = None,
    alerter: Callable[[str], Awaitable[None]] | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """Poll each pending handoff once and persist only terminal provider facts."""

    instant = now or datetime.now(timezone.utc)
    if instant.tzinfo is None:
        raise ValueError("TikTok handoff reconciliation requires an aware timestamp")
    counts = {
        "checked": 0,
        "pending": 0,
        "published": 0,
        "failed": 0,
        "expired": 0,
        "reminded": 0,
    }
    ledger = PublishLedger(settings, runs_dir=runs_dir)
    records = ledger.drafted_publications(limit=limit)
    if not records:
        return counts
    if publisher is None:
        async with TikTokPublisher(settings=settings) as live_publisher:
            return await reconcile_handoffs(
                settings,
                runs_dir=runs_dir,
                limit=limit,
                publisher=live_publisher,
                alerter=alerter,
                now=instant,
            )

    queue = CandidateQueue(settings, runs_dir=runs_dir)
    audit = AuditService(settings, runs_dir=runs_dir)
    reminder_due: list[dict[str, Any]] = []
    expired_references: list[str] = []
    for record in records:
        publish_id = str(record.get("publication_id") or "")
        thread_id = str(record.get("thread_id") or "")
        render_id = str(record.get("render_id") or "")
        if not publish_id or not thread_id or not render_id:
            continue
        status_result = await publisher.fetch_upload_status(publish_id)
        status = str(status_result.get("status") or "").upper()
        counts["checked"] += 1
        if status == "PUBLISH_COMPLETE":
            post_id = status_result.get("post_id")
            share_url = None
            if post_id:
                try:
                    share_url = await publisher.fetch_post_share_url(str(post_id))
                except Exception:  # noqa: BLE001 - completion remains a provider fact
                    share_url = None
            if ledger.record_draft_handoff_status(
                thread_id=thread_id,
                render_id=render_id,
                publish_id=publish_id,
                handoff_status=status,
                post_id=str(post_id) if post_id else None,
                share_url=share_url,
            ):
                queue.mark_inbox_published(thread_id)
                counts["published"] += 1
                audit.record_event(
                    thread_id,
                    "tiktok_handoff_published",
                    stage=PipelineStage.PUBLISHED.value,
                    payload={"has_public_post_id": bool(post_id)},
                )
        elif status == "FAILED":
            reason = str(status_result.get("failure_reason") or "unknown")
            if ledger.record_draft_handoff_status(
                thread_id=thread_id,
                render_id=render_id,
                publish_id=publish_id,
                handoff_status=status,
                failure_reason=reason,
            ):
                queue.mark_inbox_failed(thread_id, reason)
                counts["failed"] += 1
                audit.record_event(
                    thread_id,
                    "tiktok_handoff_failed",
                    stage=PipelineStage.FAILED.value,
                    payload={"reason": reason},
                )
        else:
            delivered_at = datetime.fromisoformat(
                str(record.get("updated_at"))
            ).astimezone(timezone.utc)
            age = (instant.astimezone(timezone.utc) - delivered_at).total_seconds()
            if age >= settings.tiktok_handoff_expiry_seconds:
                reason = "operator did not confirm the final result before expiry"
                if ledger.record_draft_handoff_status(
                    thread_id=thread_id,
                    render_id=render_id,
                    publish_id=publish_id,
                    handoff_status="EXPIRED",
                    failure_reason=reason,
                ):
                    queue.mark_inbox_expired(thread_id)
                    counts["expired"] += 1
                    expired_references.append(short_render_id(render_id))
                    audit.record_event(
                        thread_id,
                        "tiktok_handoff_expired",
                        stage=PipelineStage.FAILED.value,
                        payload={"reason": "operator_handoff_expired"},
                    )
                continue
            ledger.record_draft_handoff_status(
                thread_id=thread_id,
                render_id=render_id,
                publish_id=publish_id,
                handoff_status="SEND_TO_USER_INBOX",
            )
            counts["pending"] += 1
            if settings.tiktok_handoff_reminder_enabled:
                reminded_raw = record.get("handoff_reminded_at")
                reminded_at = (
                    datetime.fromisoformat(str(reminded_raw)).astimezone(timezone.utc)
                    if reminded_raw
                    else None
                )
                due = (
                    age >= settings.tiktok_handoff_first_reminder_seconds
                    if reminded_at is None
                    else (
                        instant.astimezone(timezone.utc) - reminded_at
                    ).total_seconds()
                    >= settings.tiktok_handoff_repeat_reminder_seconds
                )
                if due:
                    reminder_due.append({**record, "age_seconds": max(0.0, age)})
    if expired_references and alerter is not None:
        await alerter(
            "TikTok handoff expired without a confirmed publication outcome: "
            f"{', '.join(expired_references[:5])}. The source remains blocked from "
            "reuse. If a post is later confirmed, use /tiktok_published <id>."
        )
    if reminder_due and alerter is not None:
        oldest = max(float(record["age_seconds"]) for record in reminder_due)
        over_sla = sum(
            float(record["age_seconds"]) >= settings.tiktok_handoff_sla_seconds
            for record in reminder_due
        )
        references = ", ".join(
            _handoff_reference(record) for record in reminder_due[:5]
        )
        await alerter(
            "TikTok action required: "
            f"{len(reminder_due)} approved Inbox upload(s) still need the final "
            f"creator publish step; oldest is {max(1, int(oldest // 60))} minutes old"
            f" and {over_sla} exceed the {settings.tiktok_handoff_sla_seconds // 60}-minute SLA. "
            "Open TikTok Inbox, verify caption and visibility, then publish. "
            f"Waiting: {references}. After checking, send "
            "/tiktok_published <id> or /tiktok_failed <id>."
        )
        for record in reminder_due:
            if ledger.mark_handoff_reminded(
                thread_id=str(record["thread_id"]),
                render_id=str(record["render_id"]),
                reminded_at=instant,
            ):
                counts["reminded"] += 1
    return counts


def _handoff_reference(record: dict[str, Any]) -> str:
    """Identify the exact creator handoff without exposing a full digest."""

    render = short_render_id(str(record.get("render_id") or ""))
    account_raw = str(record.get("origin_account") or "unknown").strip().lstrip("@")
    account = f"@{account_raw[:40]}" if account_raw != "unknown" else "source unknown"
    digest = str(record.get("content_sha256") or "")[:8] or "no digest"
    return f"{render} ({account}, sha {digest})"


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Refresh final outcomes for TikTok Inbox uploads."
    )
    parser.add_argument("--runs-dir", type=Path, default=Path("runs"))
    parser.add_argument("--limit", type=int, default=100)
    args = parser.parse_args(argv)
    if not 1 <= args.limit <= 1_000:
        parser.error("--limit must be between 1 and 1000")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    settings = get_settings()
    if settings.use_mock_publisher or not settings.tiktok_draft_route_enabled:
        print(json.dumps({"skipped": "tiktok_inbox_handoff_inactive"}))
        return 0
    async def run_once() -> dict[str, int]:
        async def alert(message: str) -> None:
            await send_operational_alert(message, settings=settings)

        return await reconcile_handoffs(
            settings,
            runs_dir=args.runs_dir.resolve(),
            limit=args.limit,
            alerter=alert,
        )

    result = asyncio.run(run_once())
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
