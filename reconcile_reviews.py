"""Preview or apply stale Telegram review-registry reconciliation."""

from __future__ import annotations

import argparse
import asyncio
import json
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Sequence

from config import Settings, get_settings
from models import PipelineStage, Platform
from services.audit import AuditService
from services.candidate_queue import CandidateQueue
from services.publish_ledger import PublishLedger
from services.telegram_format import short_render_id
from services.telegram import HumanApprovalService
from services.telegram_review_registry import ReviewStatus, TelegramReviewRegistry


@dataclass(frozen=True, slots=True)
class ReviewReconciliation:
    message_id: int
    render_reference: str
    current_status: str
    proposed_status: str
    reason_code: str
    age_hours: int


def plan_reconciliation(
    settings: Settings,
    *,
    runs_dir: Path,
    now: datetime | None = None,
    stale_after: timedelta = timedelta(hours=24),
    apply: bool = False,
) -> list[ReviewReconciliation]:
    """Cross-check pending cards against ledgers and terminal audit state."""

    instant = now or datetime.now(timezone.utc)
    if instant.tzinfo is None:
        raise ValueError("review reconciliation requires a timezone-aware instant")
    if stale_after.total_seconds() <= 0:
        raise ValueError("stale review age must be positive")
    root = runs_dir.expanduser().resolve()
    registry = TelegramReviewRegistry(root / settings.telegram_review_registry_path.name)
    ledger = PublishLedger(settings, runs_dir=root)
    queue = CandidateQueue(settings, runs_dir=root)
    audit_root = AuditService(settings, runs_dir=root).runs_dir
    changes: list[ReviewReconciliation] = []
    for link in registry.pending_links():
        proposed, reason = _proposed_status(
            link.thread_id,
            link.render_id,
            ledger=ledger,
            queue=queue,
            audit_root=audit_root,
        )
        age = instant.astimezone(timezone.utc) - link.created_at.astimezone(timezone.utc)
        if proposed is None and age >= stale_after:
            proposed, reason = "expired", "stale_without_live_state"
        if proposed is None or proposed == link.status:
            continue
        item = ReviewReconciliation(
            message_id=link.message_id,
            render_reference=short_render_id(link.render_id),
            current_status=link.status,
            proposed_status=proposed,
            reason_code=reason,
            age_hours=max(0, int(age.total_seconds() // 3600)),
        )
        changes.append(item)
        if apply:
            registry.update_status(link.message_id, proposed)
    return changes


def _proposed_status(
    thread_id: str,
    render_id: str,
    *,
    ledger: PublishLedger,
    queue: CandidateQueue,
    audit_root: Path,
) -> tuple[ReviewStatus | None, str]:
    for platform in (Platform.YOUTUBE_SHORTS, Platform.TIKTOK):
        record = ledger.record_for(thread_id, platform, render_id)
        if record is None:
            continue
        status = str(record.get("status") or "")
        mapped: dict[str, ReviewStatus] = {
            "success": "published",
            "drafted": "drafted",
            "needs_reconciliation": "failed",
        }
        if status in mapped:
            return mapped[status], "publish_ledger"
    queued = queue.get_for_thread(thread_id)
    if queued is not None:
        mapped_queue: dict[str, ReviewStatus] = {
            "queued": "queued",
            "publishing": "queued",
            "published": "published",
            "drafted": "drafted",
            "failed": "failed",
            "expired": "expired",
        }
        return mapped_queue[queued.state], "candidate_queue"
    state_path = audit_root / thread_id / "latest_state.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, ValueError):
        return None, "no_live_state"
    stage = str(state.get("current_stage") or "") if isinstance(state, dict) else ""
    mapped_stage: dict[str, ReviewStatus] = {
        PipelineStage.PUBLISHED.value: "published",
        PipelineStage.REJECTED.value: "rejected",
        PipelineStage.FAILED.value: "failed",
    }
    if stage in mapped_stage:
        return mapped_stage[stage], "audit_terminal_state"
    return None, "audit_still_active"


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Preview stale Telegram review-card reconciliation."
    )
    parser.add_argument("--runs-dir", type=Path, default=Path("runs"))
    parser.add_argument("--stale-hours", type=float, default=24.0)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply the exact transitions printed by the default preview.",
    )
    parser.add_argument(
        "--clear-keyboards",
        action="store_true",
        help="Also remove buttons from reconciled Telegram cards; requires --apply.",
    )
    args = parser.parse_args(argv)
    if args.stale_hours <= 0:
        parser.error("--stale-hours must be positive")
    if args.clear_keyboards and not args.apply:
        parser.error("--clear-keyboards requires --apply")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    settings = get_settings()
    changes = plan_reconciliation(
        settings,
        runs_dir=args.runs_dir,
        stale_after=timedelta(hours=args.stale_hours),
        apply=args.apply,
    )
    if args.clear_keyboards and changes:
        asyncio.run(_clear_keyboards(settings, changes))
    print(
        json.dumps(
            {
                "applied": bool(args.apply),
                "count": len(changes),
                "changes": [asdict(item) for item in changes],
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


async def _clear_keyboards(
    settings: Settings,
    changes: list[ReviewReconciliation],
) -> None:
    """Remove obsolete controls only after the registry transition is durable."""

    async with HumanApprovalService(settings=settings) as service:
        chat_id = service._require_chat_id()
        for item in changes:
            await service._clear_inline_keyboard(
                {"chat": {"id": chat_id}, "message_id": item.message_id}
            )


if __name__ == "__main__":
    raise SystemExit(main())
