"""Preconditions guarding the explicit publication retry command."""

from __future__ import annotations

import pytest

from graph import _approval_payload_sha256
from models import PipelineState, Platform, RenderProvider, RenderedAsset

import retry_publish


def _state() -> PipelineState:
    return PipelineState(
        target_accounts=["@tennis"],
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        render_output=RenderedAsset(
            provider=RenderProvider.REMOTION,
            render_id="render-one",
            output_path="/tmp/render-one.mp4",
            content_sha256="a" * 64,
        ),
    )


def _record(**overrides) -> dict:
    record = {
        "status": "needs_reconciliation",
        "content_sha256": "a" * 64,
        "approval_sha256": None,
    }
    record.update(overrides)
    return record


def test_retry_requires_a_reconciliation_record() -> None:
    with pytest.raises(RuntimeError, match="needs_reconciliation"):
        retry_publish._verify_ledger_record(
            _record(status="in_progress"), _state()
        )


def test_retry_allows_a_render_the_ledger_never_claimed() -> None:
    """No row means the upload never started, so this is a first attempt.

    The claim is written before the provider is called, so a render with no row
    cannot have reached TikTok or YouTube. A publish refused at the claim - by
    the gate a stale row was holding - leaves exactly this state, and refusing
    it here stranded an approved render behind a full re-render and re-review.

    The operator still passes --confirm-not-published, and main() separately
    refuses if the source already carries a publication or a draft.
    """

    retry_publish._verify_ledger_record(None, _state())


def test_retry_requires_the_checkpointed_render_digest() -> None:
    with pytest.raises(RuntimeError, match="ledger digest"):
        retry_publish._verify_ledger_record(
            _record(content_sha256="b" * 64), _state()
        )


def test_retry_refuses_publish_options_changed_since_approval() -> None:
    state = _state()

    with pytest.raises(RuntimeError, match="re-run the review"):
        retry_publish._verify_ledger_record(
            _record(approval_sha256="b" * 64), state
        )

    # The digest recorded with the claim still matching means nothing drifted.
    retry_publish._verify_ledger_record(
        _record(approval_sha256=_approval_payload_sha256(state)), state
    )
    # A row claimed before the digest was recorded stays retryable.
    retry_publish._verify_ledger_record(_record(), state)


def test_retry_refuses_a_source_that_already_has_a_post_or_draft() -> None:
    """A spent source is the one case where 'no row' must not mean 'never sent'.

    A purged or rotated ledger can lose the row that described a real
    publication. The source key surviving as a success or a draft is the
    evidence that catches it before a duplicate goes out.
    """

    with pytest.raises(RuntimeError, match="already"):
        retry_publish._verify_source_unspent(
            {"tiktok:source-123"}, "tiktok:source-123"
        )

    retry_publish._verify_source_unspent({"tiktok:other"}, "tiktok:source-123")


def _reconcile_fixture(tmp_path):
    """Build a queue and review registry holding one failed-but-published run."""

    from config import Settings
    from services.candidate_queue import CandidateQueue
    from services.telegram_review_registry import (
        TelegramReviewLink,
        TelegramReviewRegistry,
    )

    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    settings = Settings(
        mock_mode=True,
        candidate_queue_path=runs_dir / "candidate_queue.sqlite",
        telegram_review_registry_path=runs_dir / "telegram_reviews.sqlite",
        publish_ledger_path=runs_dir / "publish_ledger.sqlite",
        _env_file=None,
    )
    queue = CandidateQueue(settings, runs_dir=runs_dir)
    candidate = queue.enqueue(
        thread_id="thread-one",
        source_platform=Platform.YOUTUBE_SHORTS,
        source_key="youtube_shorts:source-one",
        destination_platform=Platform.TIKTOK,
        render_id="render-one",
        content_sha256="a" * 64,
        approval_sha256="b" * 64,
        checkpoint_db=tmp_path / "checkpoints.sqlite",
        runs_dir=runs_dir,
        review_message_id=428,
    )
    queue.claim_next(Platform.TIKTOK)
    queue.mark_failed(candidate.candidate_id, "stage_failed")
    registry = TelegramReviewRegistry.from_settings(settings)
    registry.register(
        TelegramReviewLink(
            message_id=428,
            thread_id="thread-one",
            render_id="render-one",
            content_sha256="a" * 64,
            approved=True,
            status="failed",
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
        )
    )
    return settings, runs_dir, queue, registry


def test_successful_retry_catches_the_queue_and_review_card_up(tmp_path) -> None:
    """A publish outside the queue must not leave both surfaces saying 'failed'.

    The ledger is the truth about what went out. The queue record and the
    Telegram card are what a human actually reads, and until now a confirmed
    retry published the video and left both of them contradicting it.
    """

    settings, runs_dir, queue, registry = _reconcile_fixture(tmp_path)

    message_id = retry_publish._reconcile_queue_and_registry(
        settings, thread_id="thread-one", runs_dir=runs_dir
    )

    assert message_id == 428
    assert queue.get_for_thread("thread-one").state == "published"
    assert registry.get(428).status == "published"


def test_retry_reconciliation_is_safe_when_there_is_nothing_to_catch_up(
    tmp_path,
) -> None:
    """A thread published straight from the checkpoint has no queue record."""

    settings, runs_dir, queue, registry = _reconcile_fixture(tmp_path)

    assert (
        retry_publish._reconcile_queue_and_registry(
            settings, thread_id="thread-absent", runs_dir=runs_dir
        )
        is None
    )
    assert queue.get_for_thread("thread-one").state == "failed"


def test_a_retried_draft_is_recorded_as_drafted_not_published(tmp_path) -> None:
    """A draft reached the creator's drafts, so neither surface may claim a post.

    A draft finishes at the same stage as a real publication, so the caller
    reads it off the publication result and passes it down.
    """

    settings, runs_dir, queue, registry = _reconcile_fixture(tmp_path)

    retry_publish._reconcile_queue_and_registry(
        settings, thread_id="thread-one", runs_dir=runs_dir, drafted=True
    )

    assert queue.get_for_thread("thread-one").state == "drafted"
    assert registry.get(428).status == "drafted"
