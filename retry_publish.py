"""Explicitly retry one TikTok/YouTube publication confirmed not to exist."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

os.environ["LANGGRAPH_STRICT_MSGPACK"] = "true"

from langgraph.graph import END, START, StateGraph

from graph import _approval_payload_sha256, retry_publish_node
from models import PipelineStage, PipelineState
from services.checkpoint_security import private_sqlite_checkpointer
from services.candidate_queue import CandidateQueue
from services.publish_ledger import PublishLedger
from services.source_quality import canonical_source_key
from services.telegram_review_registry import TelegramReviewRegistry
from config import get_settings


DEFAULT_CHECKPOINT_DB = Path(".langgraph_checkpoints.sqlite")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Retry one publication after confirming it was not created."
    )
    parser.add_argument("--thread-id", required=True)
    parser.add_argument("--checkpoint-db", default=str(DEFAULT_CHECKPOINT_DB))
    parser.add_argument("--runs-dir", default="runs")
    parser.add_argument(
        "--confirm-not-published",
        action="store_true",
        help="Required explicit confirmation that the provider did not publish the asset.",
    )
    return parser.parse_args()


def _thread_config(thread_id: str) -> dict[str, dict[str, str]]:
    return {"configurable": {"thread_id": thread_id}}


@asynccontextmanager
async def _sqlite_checkpointer(checkpoint_db: Path) -> AsyncIterator[Any]:
    async with private_sqlite_checkpointer(checkpoint_db) as checkpointer:
        yield checkpointer


def _verify_ledger_record(
    record: dict[str, Any] | None,
    state: PipelineState,
) -> None:
    """Fail closed unless the ledger row still matches the approved render."""

    if record is None:
        # Nothing was ever claimed for this render, and the claim is written
        # before the provider is called - so this render cannot have reached
        # the destination. A publish refused at the claim, by a gate some
        # older row was holding, leaves exactly this state, and refusing it
        # here strands an approved render behind a full re-render and review.
        # main() still checks the source key separately, which is what catches
        # a ledger that lost the row to a purge rather than never writing one.
        return
    if record.get("status") != "needs_reconciliation":
        raise RuntimeError(
            "no needs_reconciliation ledger record exists for this exact render"
        )
    if record.get("content_sha256") != state.render_output.content_sha256:
        raise RuntimeError("ledger digest does not match the checkpointed render")
    approval_sha256 = record.get("approval_sha256")
    if (
        approval_sha256 is not None
        and approval_sha256 != _approval_payload_sha256(state)
    ):
        raise RuntimeError(
            "publish options changed since the human approval; re-run the review "
            "before retrying this render"
        )


def _verify_source_unspent(spent_source_keys: set[str], source_key: str) -> None:
    """Refuse a retry for a source the destination already carries.

    An absent ledger row normally proves the upload never started, because the
    claim is written first. A purged or rotated ledger breaks that inference: a
    row describing a real publication can simply be gone. The source key
    surviving as a success or a draft is the evidence that catches it, and it is
    the last thing standing between a confirmed retry and a duplicate post.
    """

    if source_key in spent_source_keys:
        raise RuntimeError(
            "this source already has a publication or draft on the destination; "
            "retrying would post a duplicate"
        )


def _reconcile_queue_and_registry(
    settings: Any,
    *,
    thread_id: str,
    runs_dir: Path,
    drafted: bool = False,
) -> int | None:
    """Catch the reporting surfaces up to a publish that bypassed the queue.

    This command publishes straight from the checkpoint, so the dispatcher never
    sees the outcome and both records it owns keep whatever they last said -
    usually 'failed', because a stranded publish is what brings anyone here. The
    publish ledger is the truth about what went out, but the queue record and
    the Telegram card are what a human reads.

    `drafted` says the upload only reached the creator's inbox, which finishes
    at the same stage as a real post and must not be reported as one.

    Returns the review message whose card still needs editing, or None when the
    thread has no queue record, which is the normal case for a retry that never
    went through the dispatcher at all.
    """

    queue = CandidateQueue(settings, runs_dir=runs_dir)
    candidate = queue.get_for_thread(thread_id)
    if candidate is None:
        return None
    if candidate.state == "failed":
        if drafted:
            queue.reconcile_drafted(candidate.candidate_id)
        else:
            queue.reconcile_published(candidate.candidate_id)
    message_id = candidate.review_message_id
    if not isinstance(message_id, int):
        return None
    registry = TelegramReviewRegistry.from_settings(settings)
    if registry.get(message_id) is None:
        return None
    registry.update_status(message_id, "drafted" if drafted else "published")
    return message_id


def _retry_graph() -> Any:
    workflow = StateGraph(PipelineState)
    workflow.add_node("retry_publish", retry_publish_node)
    workflow.add_edge(START, "retry_publish")
    workflow.add_edge("retry_publish", END)
    return workflow.compile()


async def main() -> int:
    args = parse_args()
    if not args.confirm_not_published:
        raise SystemExit(
            "refusing to retry without --confirm-not-published; "
            "check the destination account first"
        )

    runs_dir = Path(args.runs_dir).expanduser().resolve()
    os.environ["AUDIT_RUNS_DIR"] = str(runs_dir)
    os.environ["PUBLISH_LEDGER_PATH"] = str(runs_dir / "publish_ledger.sqlite")
    os.environ["RIGHTS_LEDGER_PATH"] = str(runs_dir / "rights_ledger.sqlite")
    os.environ["QUALITY_BENCHMARK_PATH"] = str(runs_dir / "quality_reviews.sqlite")
    os.environ["REVIEWER_FEEDBACK_PATH"] = str(runs_dir / "reviewer_feedback.sqlite")
    os.environ["RUN_BUDGET_PATH"] = str(runs_dir / "run_budget.sqlite")
    get_settings.cache_clear()
    settings = get_settings()
    thread_id = str(args.thread_id)
    config = _thread_config(thread_id)

    async with _sqlite_checkpointer(Path(args.checkpoint_db).expanduser()) as checkpointer:
        from graph import build_graph

        source_graph = build_graph(checkpointer=checkpointer)
        snapshot = await source_graph.aget_state(config)

    if not snapshot.values:
        raise RuntimeError("no checkpointed state found for this thread")
    state = PipelineState.model_validate(snapshot.values)
    if state.approval_status.value != "approved":
        raise RuntimeError("publication retry requires an approved checkpoint")
    if state.render_output is None:
        raise RuntimeError("publication retry requires a rendered asset")

    ledger = PublishLedger(settings=settings)
    # A worker killed mid-publish leaves an in_progress row behind; age it first so
    # this confirmed retry is not blocked by a claim nothing else can clear.
    ledger.recover_stale_claims()
    record = ledger.record_for(
        thread_id,
        state.destination_platform,
        state.render_output.render_id,
    )
    _verify_ledger_record(record, state)
    if state.active_brief is not None:
        _verify_source_unspent(
            ledger.successful_source_keys(
                source_platform=state.source_platform,
                destination_platform=state.destination_platform,
            ),
            canonical_source_key(state.active_brief.source),
        )

    result = await _retry_graph().ainvoke(
        state.model_dump(mode="json", exclude_computed_fields=True),
        config=config,
    )
    current_stage = result.get("current_stage")
    if isinstance(current_stage, PipelineStage):
        current_stage = current_stage.value
    if current_stage == PipelineStage.PUBLISHED.value:
        from approval_worker import (
            _delivered_only_to_drafts,
            _edit_review_status,
            _review_status_message,
        )

        drafted = _delivered_only_to_drafts(result)
        message_id = _reconcile_queue_and_registry(
            settings, thread_id=thread_id, runs_dir=runs_dir, drafted=drafted
        )
        if message_id is not None:
            # Best effort by design: the video is already delivered, so a
            # Telegram outage must not turn a success into a failure here.
            await _edit_review_status(
                settings,
                message_id,
                _review_status_message(
                    approved=True, current_stage=current_stage, drafted=drafted
                ),
            )
    print(json.dumps(result, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
