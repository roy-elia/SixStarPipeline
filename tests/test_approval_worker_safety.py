"""Focused safety tests for approval-worker locking and publication budgets."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import approval_worker
from config import Settings
from models import MAX_FEEDBACK_CATEGORIES, Platform
from services.reviewer_feedback import (
    FeedbackCategory,
    FeedbackStore,
    ReviewerFeedback,
    TelegramReviewOutcome,
    classify_feedback,
)
from services.run_budget import BudgetExceeded, DailyCeilings, RunBudget
from services.telegram import TelegramReviewSession
from services.watermark_policy import watermark_repair_policy_fingerprint
from services.watermark_quarantine import WatermarkQuarantineStore


def _live_settings(tmp_path, *, max_attempts: int = 1) -> Settings:
    return Settings(
        mock_mode=False,
        mock_scraper=True,
        mock_strategist=True,
        mock_renderer=False,
        mock_telegram=False,
        mock_optimizer=True,
        mock_publisher=False,
        telegram_bot_token="test-token",
        telegram_chat_id="1",
        telegram_allowed_user_ids={1},
        source_rights_confirmed=True,
        approved_source_accounts={"authorized"},
        youtube_access_token="test-access-token",
        run_budget_path=tmp_path / "budget" / "run_budget.sqlite",
        run_budget_max_daily_publish_attempts=max_attempts,
        _env_file=None,
    )


def test_live_approval_consumes_one_publish_attempt(tmp_path, monkeypatch) -> None:
    settings = _live_settings(tmp_path)
    monkeypatch.setattr(approval_worker, "get_settings", lambda: settings)

    approval_worker._reserve_publish_attempt(
        thread_id="thread-1",
        content_sha256="a" * 64,
        approved=True,
    )

    snapshot = RunBudget(
        settings.run_budget_path,
        DailyCeilings(
            scraper_usd=settings.run_budget_max_daily_scraper_usd,
            scraper_runs=settings.run_budget_max_daily_scraper_runs,
            renders=settings.run_budget_max_daily_renders,
            publish_attempts=1,
        ),
    ).usage()
    assert snapshot.committed.publish_attempts == 1


def test_duplicate_approved_resume_cannot_consume_twice(tmp_path, monkeypatch) -> None:
    settings = _live_settings(tmp_path, max_attempts=2)
    monkeypatch.setattr(approval_worker, "get_settings", lambda: settings)
    kwargs = {
        "thread_id": "thread-1",
        "content_sha256": "b" * 64,
        "approved": True,
    }

    approval_worker._reserve_publish_attempt(**kwargs)
    with pytest.raises(RuntimeError, match="already consumed"):
        approval_worker._reserve_publish_attempt(**kwargs)


def test_publish_budget_fails_closed(tmp_path, monkeypatch) -> None:
    settings = _live_settings(tmp_path, max_attempts=0)
    monkeypatch.setattr(approval_worker, "get_settings", lambda: settings)

    with pytest.raises(BudgetExceeded):
        approval_worker._reserve_publish_attempt(
            thread_id="thread-1",
            content_sha256="c" * 64,
            approved=True,
        )


@pytest.mark.asyncio
async def test_thread_lock_serializes_workers(tmp_path) -> None:
    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    order: list[str] = []

    async def first() -> None:
        async with approval_worker._approval_thread_lock(tmp_path, "same-thread"):
            order.append("first-enter")
            first_entered.set()
            await release_first.wait()
            order.append("first-exit")

    async def second() -> None:
        await first_entered.wait()
        async with approval_worker._approval_thread_lock(tmp_path, "same-thread"):
            order.append("second-enter")

    first_task = asyncio.create_task(first())
    second_task = asyncio.create_task(second())
    await first_entered.wait()
    await asyncio.sleep(0.05)
    assert order == ["first-enter"]
    release_first.set()
    await asyncio.gather(first_task, second_task)
    assert order == ["first-enter", "first-exit", "second-enter"]


def test_rejected_or_mocked_decision_uses_no_budget(tmp_path, monkeypatch) -> None:
    settings = Settings(
        mock_mode=True,
        run_budget_path=tmp_path / "budget.sqlite",
        _env_file=None,
    )
    monkeypatch.setattr(approval_worker, "get_settings", lambda: settings)

    approval_worker._reserve_publish_attempt(
        thread_id="thread-1",
        content_sha256="d" * 64,
        approved=False,
    )
    assert not settings.run_budget_path.exists()


def test_worker_persists_feedback_before_resume(tmp_path) -> None:
    settings = Settings(
        mock_mode=True,
        reviewer_feedback_path=tmp_path / "reviewer_feedback.sqlite",
        reviewer_feedback_max_examples=10,
        _env_file=None,
    )
    review = TelegramReviewOutcome(
        approved=False,
        feedback_text="The video is squished.",
        categories=[FeedbackCategory.SQUISHED_VIDEO],
    )

    record_id = approval_worker._record_review_feedback(
        settings=settings,
        thread_id="thread-1",
        interrupt_payload={
            "render_id": "render-1",
            "content_sha256": "e" * 64,
            "source_platform": "youtube_shorts",
            "destination_platform": "tiktok",
            "origin_account": "example_creator_b",
            "source_id": "source-1",
        },
        review=review,
    )

    assert record_id > 0
    assert FeedbackStore.from_settings(settings).category_counts() == {
        FeedbackCategory.SQUISHED_VIDEO: 1
    }


def test_approval_with_watermark_feedback_stays_approved() -> None:
    """An explicit Approve press outranks anything the note is read to mean.

    The classifier matches the bare word, so it cannot tell a defect report
    from a policy note. Guessing wrong used to silently discard a finished
    video, which is a worse failure than the one the guard was aimed at.
    """

    review = TelegramReviewOutcome(
        approved=True,
        feedback_text=(
            "Perfect concept, but there is a watermakr by Sinner AEP that needs "
            "a clean replacement."
        ),
        categories=[FeedbackCategory.AEP_STYLE_MISMATCH],
    )

    resolved = approval_worker._reconcile_feedback_categories(review)

    assert resolved.approved is True
    # Still learned from, so the standing preference keeps improving.
    assert FeedbackCategory.SOURCE_WATERMARK in resolved.categories


def test_a_button_only_rejection_records_the_reason_it_was_given() -> None:
    """The reason button is the reviewer saying why, and it must be recorded.

    ``categories`` used to be filled only by classifying typed text, so a Reject
    with a reason picked and no note stored ``[]`` - the pick reached the
    revision but never the ledger. Six real rejections were logged that way
    before it was caught, five of them source_watermark, which is exactly the
    count the standing preference reads.
    """

    review = TelegramReviewOutcome(
        approved=False,
        reason=FeedbackCategory.SOURCE_WATERMARK,
    )

    resolved = approval_worker._reconcile_feedback_categories(review)

    assert resolved.categories == [FeedbackCategory.SOURCE_WATERMARK]


def test_the_picked_reason_outranks_what_the_text_classifier_read() -> None:
    """The model calls the reason authoritative, so it wins outright.

    The classifier matches bare words and gets polarity wrong; the reviewer
    pressed a button that says precisely what they meant. When the two disagree
    the button is the one that spends the render.
    """

    review = TelegramReviewOutcome(
        approved=False,
        feedback_text="The crop is squished and the hook is weak.",
        reason=FeedbackCategory.SOURCE_WATERMARK,
    )

    resolved = approval_worker._reconcile_feedback_categories(review)

    assert resolved.categories[0] == FeedbackCategory.SOURCE_WATERMARK
    # What the note said is still learned from, just not ahead of the button.
    assert FeedbackCategory.BAD_CROP in resolved.categories


def test_a_terminal_rejection_without_a_reason_stays_empty() -> None:
    """On the last round the reason keyboard is never shown, so [] is correct.

    Two of the nine empty records were this, not a dropped pick. Inventing a
    category for them would teach the preference something nobody said.
    """

    review = TelegramReviewOutcome(approved=False)

    resolved = approval_worker._reconcile_feedback_categories(review)

    assert resolved.categories == []


def test_an_effusive_no_reason_note_stays_within_the_category_cap() -> None:
    """model_copy skips validation, so the classify branch must cap itself.

    A terminal-round Reject can carry a note matching more patterns than
    ReviewerFeedback.categories accepts; recording it must not turn into a
    ValidationError after the reviewer has already decided.
    """

    review = TelegramReviewOutcome(
        approved=False,
        feedback_text=(
            "Boring source with no tennis action and a weak moment. The crop "
            "is off with black bars and it looks squished. Text covers the "
            "action and the text is too long with a tacky font. Weak hook, "
            "wrong title, bad audio, and the video is too long."
        ),
    )
    # Premise: the note really does overflow the cap before reconciliation.
    assert len(classify_feedback(review.feedback_text)) > MAX_FEEDBACK_CATEGORIES

    resolved = approval_worker._reconcile_feedback_categories(review)

    assert len(resolved.categories) <= MAX_FEEDBACK_CATEGORIES
    # The capped list must construct the persisted model without raising.
    ReviewerFeedback(
        thread_id="thread-1",
        render_id="render-1",
        content_sha256="a" * 64,
        approved=False,
        feedback_text=review.feedback_text,
        categories=resolved.categories,
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
    )


def test_a_forward_looking_watermark_note_keeps_the_approval() -> None:
    """The note that exposed this: a rule for next time, not a defect now."""

    review = TelegramReviewOutcome(
        approved=True,
        feedback_text=(
            "For this video it was acceptable to crop it to hide the watermark "
            "but usually we shouldn't do that"
        ),
    )

    resolved = approval_worker._reconcile_feedback_categories(review)

    assert resolved.approved is True


def test_an_approval_mentioning_a_watermark_is_warned_about() -> None:
    review = TelegramReviewOutcome(
        approved=True,
        feedback_text="There is a watermark bottom right.",
        categories=[FeedbackCategory.SOURCE_WATERMARK],
    )

    assert approval_worker._watermark_warning(review) is not None


def test_an_approval_without_a_watermark_note_is_not_warned_about() -> None:
    review = TelegramReviewOutcome(
        approved=True,
        feedback_text="Perfect, this is the AEP style we want.",
        categories=[FeedbackCategory.AEP_STYLE_MISMATCH],
    )

    assert approval_worker._watermark_warning(review) is None


def test_a_rejection_is_never_warned_about() -> None:
    review = TelegramReviewOutcome(
        approved=False,
        feedback_text="There is a watermark bottom right.",
        categories=[FeedbackCategory.SOURCE_WATERMARK],
    )

    assert approval_worker._watermark_warning(review) is None


def test_nonblocking_feedback_preserves_explicit_approval() -> None:
    review = TelegramReviewOutcome(
        approved=True,
        feedback_text="Perfect, this is the AEP style we want.",
        categories=[FeedbackCategory.AEP_STYLE_MISMATCH],
    )

    resolved = approval_worker._reconcile_feedback_categories(review)

    assert resolved.approved is True


@pytest.mark.asyncio
async def test_status_notification_failure_is_nonfatal(tmp_path, monkeypatch) -> None:
    class BrokenApprovalService:
        def __init__(self, *, settings) -> None:
            del settings

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def send_status_update(self, _message: str) -> None:
            raise RuntimeError("Telegram unavailable")

    monkeypatch.setattr(approval_worker, "HumanApprovalService", BrokenApprovalService)

    sent = await approval_worker._send_status_update(
        Settings(mock_mode=True, _env_file=None),
        "done",
    )

    assert sent is False


@pytest.mark.asyncio
async def test_approval_timeout_leaves_thread_pending(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = Settings(mock_mode=True, _env_file=None)

    def fake_get_settings() -> Settings:
        return settings

    fake_get_settings.cache_clear = lambda: None  # type: ignore[attr-defined]

    @asynccontextmanager
    async def fake_context(*_args, **_kwargs):
        yield object()

    class TimeoutApprovalService:
        def __init__(self, *, settings) -> None:
            del settings

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def send_for_publish_review(self, **_kwargs):
            raise TimeoutError("review expired")

    events: list[dict] = []

    class FakeAuditService:
        def __init__(self, **_kwargs) -> None:
            pass

        def record_event(self, **kwargs) -> None:
            events.append(kwargs)

    async def pending_payload(_app, _config):
        return {
            "output_path": str(tmp_path / "render.mp4"),
            "render_id": "render-1",
            "content_sha256": "a" * 64,
            "approval_sha256": "b" * 64,
            "source_platform": "youtube_shorts",
            "destination_platform": "tiktok",
        }

    monkeypatch.setattr(
        approval_worker,
        "parse_args",
        lambda: SimpleNamespace(
            thread_id="thread-timeout",
            checkpoint_db=str(tmp_path / "checkpoints.sqlite"),
            runs_dir=str(tmp_path / "runs"),
            if_pending=False,
        ),
    )
    monkeypatch.setattr(approval_worker, "get_settings", fake_get_settings)
    monkeypatch.setattr(approval_worker, "_bootstrap_oauth_token_store", lambda: None)
    monkeypatch.setattr(approval_worker, "_approval_thread_lock", fake_context)
    monkeypatch.setattr(approval_worker, "_sqlite_checkpointer", fake_context)
    monkeypatch.setattr(approval_worker, "build_graph", lambda **_kwargs: object())
    monkeypatch.setattr(approval_worker, "_pending_interrupt_payload", pending_payload)
    monkeypatch.setattr(approval_worker, "HumanApprovalService", TimeoutApprovalService)
    monkeypatch.setattr(approval_worker, "AuditService", FakeAuditService)

    exit_code = await approval_worker.main()

    assert exit_code == approval_worker.EXIT_APPROVAL_TIMEOUT
    assert events[0]["event_type"] == "approval_worker_timeout"
    assert '"pending_approval": true' in capsys.readouterr().out


def test_review_status_message_reports_terminal_decision() -> None:
    assert approval_worker._review_status_message(
        approved=True,
        current_stage="published",
    ) == (
        "[PIPELINE UPDATE] Run complete\n\n"
        "Update: Published successfully."
    )
    rejected = approval_worker._review_status_message(
        approved=False,
        current_stage="rejected",
    )
    assert rejected.startswith("[PIPELINE UPDATE] Review complete")
    assert "nothing was published" in rejected


@pytest.mark.asyncio
async def test_publish_timeout_is_not_retried_and_updates_review_status(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(
        mock_mode=True,
        telegram_review_registry_path=tmp_path / "telegram_reviews.sqlite",
        _env_file=None,
    )

    def fake_get_settings() -> Settings:
        return settings

    fake_get_settings.cache_clear = lambda: None  # type: ignore[attr-defined]

    @asynccontextmanager
    async def fake_context(*_args, **_kwargs):
        yield object()

    status_messages: list[tuple[int | None, str]] = []

    class ApprovalService:
        def __init__(self, *, settings) -> None:
            del settings

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def send_for_publish_review(self, **_kwargs):
            return TelegramReviewSession(
                outcome=TelegramReviewOutcome(approved=True),
                details_message_id=77,
            )

        async def edit_review_status(
            self,
            details_message_id: int | None,
            message: str,
        ) -> None:
            status_messages.append((details_message_id, message))

    class FailingApp:
        calls = 0

        async def ainvoke(self, *_args, **_kwargs):
            self.calls += 1
            raise TimeoutError("TikTok request timed out")

    app = FailingApp()
    events: list[dict] = []

    class FakeAuditService:
        def __init__(self, **_kwargs) -> None:
            pass

        def record_event(self, **kwargs) -> None:
            events.append(kwargs)

    async def pending_payload(_app, _config):
        return {
            "output_path": str(tmp_path / "render.mp4"),
            "render_id": "render-1",
            "content_sha256": "a" * 64,
            "approval_sha256": "b" * 64,
            "source_platform": "youtube_shorts",
            "destination_platform": "tiktok",
            "brief_summary": "Review this exact TikTok post.",
        }

    monkeypatch.setattr(
        approval_worker,
        "parse_args",
        lambda: SimpleNamespace(
            thread_id="thread-publish-timeout",
            checkpoint_db=str(tmp_path / "checkpoints.sqlite"),
            runs_dir=str(tmp_path / "runs"),
            if_pending=False,
        ),
    )
    monkeypatch.setattr(approval_worker, "get_settings", fake_get_settings)
    monkeypatch.setattr(approval_worker, "_bootstrap_oauth_token_store", lambda: None)
    monkeypatch.setattr(approval_worker, "_approval_thread_lock", fake_context)
    monkeypatch.setattr(approval_worker, "_sqlite_checkpointer", fake_context)
    monkeypatch.setattr(approval_worker, "build_graph", lambda **_kwargs: app)
    monkeypatch.setattr(approval_worker, "_pending_interrupt_payload", pending_payload)
    monkeypatch.setattr(approval_worker, "HumanApprovalService", ApprovalService)
    monkeypatch.setattr(approval_worker, "AuditService", FakeAuditService)
    monkeypatch.setattr(approval_worker, "_record_review_feedback", lambda **_kwargs: 1)
    monkeypatch.setattr(approval_worker, "_reserve_publish_attempt", lambda **_kwargs: None)

    exit_code = await approval_worker.main()

    assert exit_code == approval_worker.EXIT_PIPELINE_ERROR
    assert app.calls == 1
    assert status_messages[0][0] == 77
    assert status_messages[0][1].startswith("[PIPELINE UPDATE] Publishing")
    assert status_messages[1][0] == 77
    assert "no automatic retry" in status_messages[1][1].casefold()
    assert events[-1]["event_type"] == "approval_worker_resume_failed"


def test_queued_candidate_is_bound_to_exact_approval_digest(tmp_path) -> None:
    candidate = approval_worker.QueuedCandidate(
        candidate_id="c" * 64,
        thread_id="thread-queued",
        source_platform=Platform.TIKTOK,
        source_key="tiktok:source-queued",
        destination_platform=Platform.YOUTUBE_SHORTS,
        render_id="render-queued",
        content_sha256="a" * 64,
        approval_sha256="b" * 64,
        checkpoint_db=tmp_path / "checkpoints.sqlite",
        runs_dir=tmp_path,
        review_message_id=77,
        state="publishing",
        attempts=1,
        approved_at=datetime(2026, 7, 26, tzinfo=timezone.utc),
        lease_expires_at=None,
    )
    payload = {
        "render_id": "render-queued",
        "source_platform": Platform.TIKTOK.value,
        "source_key": "tiktok:source-queued",
    }

    approval_worker._validate_queued_candidate(
        candidate,
        interrupt_payload=payload,
        content_sha256="a" * 64,
        approval_sha256="b" * 64,
        publish_target=Platform.YOUTUBE_SHORTS,
    )
    with pytest.raises(ValueError, match="approval digest"):
        approval_worker._validate_queued_candidate(
            candidate,
            interrupt_payload=payload,
            content_sha256="a" * 64,
            approval_sha256="d" * 64,
            publish_target=Platform.YOUTUBE_SHORTS,
        )


def test_transient_classification_is_narrow() -> None:
    import sqlite3

    assert approval_worker._is_transient_error(
        sqlite3.OperationalError("database is locked")
    )
    assert not approval_worker._is_transient_error(
        sqlite3.OperationalError("no such table: checkpoints")
    )
    assert not approval_worker._is_transient_error(
        RuntimeError("this approved publication attempt was already consumed")
    )


@pytest.mark.asyncio
async def test_locked_store_defers_instead_of_discarding_an_approval(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlite3

    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    candidate = approval_worker.QueuedCandidate(
        candidate_id="c" * 64,
        thread_id="thread-queued",
        source_platform=Platform.TIKTOK,
        source_key="tiktok:source-queued",
        destination_platform=Platform.YOUTUBE_SHORTS,
        render_id="render-queued",
        content_sha256="a" * 64,
        approval_sha256="b" * 64,
        checkpoint_db=tmp_path / "checkpoints.sqlite",
        runs_dir=runs_dir,
        review_message_id=77,
        state="publishing",
        attempts=1,
        approved_at=datetime(2026, 7, 26, tzinfo=timezone.utc),
        lease_expires_at=None,
    )
    failures: list[str] = []
    events: list[dict] = []

    class FakeQueue:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def get_for_thread(self, _thread_id: str):
            return candidate

        def mark_failed(self, _candidate_id: str, error_type: str) -> None:
            failures.append(error_type)

    class FakeAuditService:
        def record_event(self, **kwargs) -> None:
            events.append(kwargs)

    def locked(**_kwargs) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(approval_worker, "CandidateQueue", FakeQueue)
    monkeypatch.setattr(approval_worker, "_reserve_publish_attempt", locked)

    exit_code = await approval_worker._resume_queued_candidate(
        app=object(),
        config={},
        settings=Settings(mock_mode=True, _env_file=None),
        audit=FakeAuditService(),
        thread_id="thread-queued",
        interrupt_payload={
            "render_id": "render-queued",
            "source_platform": Platform.TIKTOK.value,
            "source_key": "tiktok:source-queued",
        },
        content_sha256="a" * 64,
        approval_sha256="b" * 64,
        publish_target=Platform.YOUTUBE_SHORTS,
        runs_dir=runs_dir,
    )

    assert exit_code == approval_worker.EXIT_TRANSIENT_ERROR
    # The lease stays intact: a locked store is not a verdict on the content.
    assert failures == []
    assert events[-1]["event_type"] == "queued_publication_deferred"


def test_worker_environment_addresses_the_parent_run_scoped_stores(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scheduler

    runs_dir = tmp_path / "child-runs"
    monkeypatch.setattr(approval_worker.os, "environ", {})
    approval_worker._set_run_artifact_environment(runs_dir)
    child = dict(approval_worker.os.environ)

    monkeypatch.setattr(scheduler.os, "environ", {})
    scheduler._set_child_artifact_environment(runs_dir)
    parent = dict(scheduler.os.environ)

    # Every store the scheduler pins for its children must resolve identically
    # here, or approval binds to a different queue than the one it was queued in.
    assert child == parent
    assert child["CANDIDATE_QUEUE_PATH"] == str(runs_dir / "candidate_queue.sqlite")
    assert child["TELEGRAM_REVIEW_REGISTRY_PATH"] == str(
        runs_dir / "telegram_reviews.sqlite"
    )
    assert child["TELEGRAM_NOTIFICATION_STATE_PATH"] == str(
        runs_dir / "telegram_notifications.sqlite"
    )
    assert child["SOURCE_WATERMARK_QUARANTINE_PATH"] == str(
        runs_dir / "watermark-quarantine.sqlite"
    )


def test_a_draft_reads_as_a_draft_on_the_review_card() -> None:
    """The card is where the human learns whether anything is public yet.

    A TikTok draft reaches stage 'published' like any post does, so the stage
    alone cannot tell them apart - and telling the reviewer their video is
    published when it is still waiting on them is the one thing this message
    must never do.

    It must also name the right place. The inbox route sends a notification to
    the Inbox tab; it never writes to Drafts, so a message that says "drafts"
    sends the creator to an empty screen and the upload looks lost.
    """

    message = approval_worker._review_status_message(
        approved=True,
        current_stage="published",
        drafted=True,
    )
    assert "Inbox" in message
    assert "notification" in message
    assert "not under Drafts" in message
    published = approval_worker._review_status_message(
        approved=True,
        current_stage="published",
    )
    assert published.startswith("[PIPELINE UPDATE] Run complete")
    assert "Published successfully" in published


def test_only_a_drafted_publication_result_counts_as_a_draft() -> None:
    assert approval_worker._delivered_only_to_drafts(
        {"publication_results": {"tiktok": {"state": "drafted"}}}
    ) is True
    assert approval_worker._delivered_only_to_drafts(
        {"publication_results": {"youtube_shorts": {"state": "published"}}}
    ) is False
    # A run that published one destination and drafted another is not a draft.
    assert approval_worker._delivered_only_to_drafts(
        {
            "publication_results": {
                "tiktok": {"state": "drafted"},
                "youtube_shorts": {"state": "published"},
            }
        }
    ) is False
    assert approval_worker._delivered_only_to_drafts({}) is False


def test_settled_review_removes_only_qa_pngs_beside_the_render(tmp_path) -> None:
    render = tmp_path / "render.mp4"
    render.write_bytes(b"video")
    preview = tmp_path / "render.watermark-qa-01.png"
    preview.write_bytes(b"qa")
    same_directory_unrelated = tmp_path / "keep.png"
    same_directory_unrelated.write_bytes(b"keep")
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    unrelated = outside / "keep.png"
    unrelated.write_bytes(b"keep")

    approval_worker._remove_watermark_qa_previews(
        str(render),
        {
            "watermark_qa_preview_paths": [
                str(preview),
                str(same_directory_unrelated),
                str(unrelated),
                str(tmp_path / "not-a-preview.txt"),
            ]
        },
    )

    assert not preview.exists()
    assert same_directory_unrelated.read_bytes() == b"keep"
    assert unrelated.read_bytes() == b"keep"


def test_clean_repair_approval_clears_the_reviewer_report_streak(tmp_path) -> None:
    settings = Settings(
        source_watermark_quarantine_path=tmp_path / "watermark.sqlite",
        _env_file=None,
    )
    fingerprint = watermark_repair_policy_fingerprint(settings)
    store = WatermarkQuarantineStore(settings)
    store.record_reviewer_report(
        "licensed_source",
        policy_fingerprint=fingerprint,
    )

    quarantined = approval_worker._record_watermark_cleanup_review(
        settings,
        {
            "origin_account": "licensed_source",
            "source_mark_resolution": "repaired",
        },
        TelegramReviewOutcome(approved=True),
    )

    health = store.get("licensed_source", policy_fingerprint=fingerprint)
    assert quarantined is False
    assert health is not None
    assert health.consecutive_reviewer_reports == 0
    assert health.attempts == 0


def test_reviewer_watermark_report_updates_only_repaired_outputs(tmp_path) -> None:
    settings = Settings(
        source_watermark_quarantine_path=tmp_path / "watermark.sqlite",
        source_watermark_quarantine_reviewer_threshold=1,
        _env_file=None,
    )
    review = TelegramReviewOutcome(
        approved=False,
        categories=[FeedbackCategory.SOURCE_WATERMARK],
    )

    quarantined = approval_worker._record_watermark_cleanup_review(
        settings,
        {
            "origin_account": "licensed_source",
            "source_mark_resolution": "repaired",
        },
        review,
    )
    ignored = approval_worker._record_watermark_cleanup_review(
        settings,
        {
            "origin_account": "cropped_source",
            "source_mark_resolution": "cropped",
        },
        review,
    )

    fingerprint = watermark_repair_policy_fingerprint(settings)
    store = WatermarkQuarantineStore(settings)
    assert quarantined is True
    assert ignored is False
    assert store.get("licensed_source", policy_fingerprint=fingerprint) is not None
    assert store.get("cropped_source", policy_fingerprint=fingerprint) is None
