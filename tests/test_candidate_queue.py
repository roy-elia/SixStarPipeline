"""Hermetic tests for the approved-candidate queue."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import services.candidate_queue as candidate_queue
from config import Settings
from models import Platform
from services.candidate_queue import SCHEMA_VERSION, CandidateQueue
from services.checkpoint_security import dedicated_storage_path


NOW = datetime(2026, 7, 26, 8, 0, tzinfo=timezone.utc)


def _queue(tmp_path: Path) -> tuple[CandidateQueue, Path, Path]:
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    checkpoint = tmp_path / "checkpoints.sqlite"
    settings = Settings(
        mock_mode=True,
        candidate_queue_path=runs_dir / "candidate_queue.sqlite",
        _env_file=None,
    )
    return CandidateQueue(settings, runs_dir=runs_dir), runs_dir, checkpoint


def _enqueue(
    queue: CandidateQueue,
    runs_dir: Path,
    checkpoint: Path,
    *,
    suffix: str,
    now: datetime = NOW,
) -> str:
    candidate = queue.enqueue(
        thread_id=f"thread-{suffix}",
        source_platform=Platform.TIKTOK,
        source_key=f"tiktok:source-{suffix}",
        destination_platform=Platform.YOUTUBE_SHORTS,
        render_id=f"render-{suffix}",
        content_sha256=suffix[0] * 64,
        approval_sha256=suffix[-1] * 64,
        checkpoint_db=checkpoint,
        runs_dir=runs_dir,
        review_message_id=100 + len(suffix),
        now=now,
    )
    return candidate.candidate_id


def test_enqueue_is_idempotent_and_private(tmp_path: Path) -> None:
    queue, runs_dir, checkpoint = _queue(tmp_path)

    first = _enqueue(queue, runs_dir, checkpoint, suffix="ab")
    second = _enqueue(queue, runs_dir, checkpoint, suffix="ab")

    assert first == second
    assert queue.queued_count(Platform.YOUTUBE_SHORTS) == 1
    assert queue.queued_source_keys(
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
    ) == {"tiktok:source-ab"}
    assert queue.path.stat().st_mode & 0o777 == 0o600
    assert queue.path.parent.stat().st_mode & 0o777 == 0o700


def test_queue_claims_oldest_candidate_and_marks_terminal_state(tmp_path: Path) -> None:
    queue, runs_dir, checkpoint = _queue(tmp_path)
    first_id = _enqueue(
        queue,
        runs_dir,
        checkpoint,
        suffix="ab",
        now=NOW,
    )
    second_id = _enqueue(
        queue,
        runs_dir,
        checkpoint,
        suffix="cd",
        now=NOW + timedelta(minutes=1),
    )

    first = queue.claim_next(Platform.YOUTUBE_SHORTS, now=NOW + timedelta(hours=1))
    assert first is not None
    assert first.candidate_id == first_id
    assert first.state == "publishing"
    assert first.attempts == 1
    queue.mark_published(first.candidate_id, now=NOW + timedelta(hours=1, minutes=1))

    second = queue.claim_next(
        Platform.YOUTUBE_SHORTS,
        now=NOW + timedelta(hours=1, minutes=2),
    )
    assert second is not None
    assert second.candidate_id == second_id
    queue.mark_failed(second.candidate_id, "provider_timeout")

    assert queue.queued_count(Platform.YOUTUBE_SHORTS) == 0
    assert queue.get_for_thread("thread-ab").state == "published"  # type: ignore[union-attr]
    assert queue.get_for_thread("thread-cd").state == "failed"  # type: ignore[union-attr]


def test_active_source_cannot_be_queued_twice_but_failed_source_can_be_replaced(
    tmp_path: Path,
) -> None:
    queue, runs_dir, checkpoint = _queue(tmp_path)
    first_id = _enqueue(queue, runs_dir, checkpoint, suffix="ab")

    with pytest.raises(ValueError, match="already queued"):
        queue.enqueue(
            thread_id="thread-duplicate",
            source_platform=Platform.TIKTOK,
            source_key="tiktok:source-ab",
            destination_platform=Platform.YOUTUBE_SHORTS,
            render_id="render-duplicate",
            content_sha256="e" * 64,
            approval_sha256="f" * 64,
            checkpoint_db=checkpoint,
            runs_dir=runs_dir,
            review_message_id=None,
        )

    claimed = queue.claim_next(Platform.YOUTUBE_SHORTS, now=NOW)
    assert claimed is not None and claimed.candidate_id == first_id
    queue.mark_failed(claimed.candidate_id, "provider_timeout", now=NOW)

    replacement = queue.enqueue(
        thread_id="thread-replacement",
        source_platform=Platform.TIKTOK,
        source_key="tiktok:source-ab",
        destination_platform=Platform.YOUTUBE_SHORTS,
        render_id="render-replacement",
        content_sha256="1" * 64,
        approval_sha256="2" * 64,
        checkpoint_db=checkpoint,
        runs_dir=runs_dir,
        review_message_id=None,
        now=NOW + timedelta(minutes=1),
    )
    assert replacement.state == "queued"


def test_expired_publication_lease_is_recovered_once(tmp_path: Path) -> None:
    queue, runs_dir, checkpoint = _queue(tmp_path)
    candidate_id = _enqueue(queue, runs_dir, checkpoint, suffix="ab")

    first = queue.claim_next(
        Platform.YOUTUBE_SHORTS,
        now=NOW,
        lease_seconds=60,
    )
    recovered = queue.claim_next(
        Platform.YOUTUBE_SHORTS,
        now=NOW + timedelta(seconds=61),
        lease_seconds=60,
    )

    assert first is not None and recovered is not None
    assert first.candidate_id == candidate_id == recovered.candidate_id
    assert recovered.attempts == 2


def test_old_unused_backup_expires(tmp_path: Path) -> None:
    queue, runs_dir, checkpoint = _queue(tmp_path)
    _enqueue(queue, runs_dir, checkpoint, suffix="ab", now=NOW)

    expired = queue.prune_expired(
        now=NOW + timedelta(days=8),
        retention_days=7,
    )

    assert expired == 1
    assert queue.queued_count(Platform.YOUTUBE_SHORTS) == 0
    assert queue.get_for_thread("thread-ab").state == "expired"  # type: ignore[union-attr]


def test_reopening_the_queue_runs_no_schema_writes(
    tmp_path: Path,
    monkeypatch,
) -> None:
    queue, runs_dir, checkpoint = _queue(tmp_path)
    _enqueue(queue, runs_dir, checkpoint, suffix="ab")
    with sqlite3.connect(queue.path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION

    statements: list[str] = []
    real_connect = sqlite3.connect

    def _tracing_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        connection = real_connect(*args, **kwargs)  # type: ignore[arg-type]
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(candidate_queue.sqlite3, "connect", _tracing_connect)
    reopened = CandidateQueue(queue.settings, runs_dir=runs_dir)

    assert not any(
        "DROP INDEX" in statement or "DELETE FROM" in statement
        for statement in statements
    )
    assert reopened.queued_count(Platform.YOUTUBE_SHORTS) == 1
    with pytest.raises(ValueError, match="already queued"):
        reopened.enqueue(
            thread_id="thread-duplicate",
            source_platform=Platform.TIKTOK,
            source_key="tiktok:source-ab",
            destination_platform=Platform.YOUTUBE_SHORTS,
            render_id="render-duplicate",
            content_sha256="e" * 64,
            approval_sha256="f" * 64,
            checkpoint_db=checkpoint,
            runs_dir=runs_dir,
            review_message_id=None,
        )


def test_queue_refuses_an_unknown_schema_version(tmp_path: Path) -> None:
    queue, runs_dir, _ = _queue(tmp_path)
    with sqlite3.connect(queue.path) as connection:
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")

    with pytest.raises(RuntimeError, match="unsupported candidate queue schema"):
        CandidateQueue(queue.settings, runs_dir=runs_dir)


def test_queue_rejects_non_sha256_approval_binding(tmp_path: Path) -> None:
    queue, runs_dir, checkpoint = _queue(tmp_path)

    with pytest.raises(ValueError, match="content_sha256"):
        queue.enqueue(
            thread_id="thread-invalid",
            source_platform=Platform.TIKTOK,
            source_key="tiktok:invalid",
            destination_platform=Platform.YOUTUBE_SHORTS,
            render_id="render-invalid",
            content_sha256="not-a-digest",
            approval_sha256="b" * 64,
            checkpoint_db=checkpoint,
            runs_dir=runs_dir,
            review_message_id=None,
        )


def test_mock_approvals_use_a_separate_queue_file(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    mocked = Settings(
        mock_mode=True,
        candidate_queue_path=runs_dir / "candidate_queue.sqlite",
        _env_file=None,
    )
    assert mocked.use_mock_publisher is True
    live_path = dedicated_storage_path(runs_dir / "candidate_queue.sqlite", "ledgers")
    mock_path = CandidateQueue.storage_path(mocked, runs_dir)

    # Mock mode auto-approves, so its machine approvals must never land in the
    # queue the live publication worker drains.
    assert live_path.name == "candidate_queue.sqlite"
    assert mock_path.name == "candidate_queue.mock.sqlite"
    assert CandidateQueue(mocked, runs_dir=runs_dir).path == mock_path
    assert not live_path.exists()


def test_active_thread_ids_cover_only_unfinished_publications(tmp_path: Path) -> None:
    queue, runs_dir, checkpoint = _queue(tmp_path)
    _enqueue(queue, runs_dir, checkpoint, suffix="ab")
    _enqueue(queue, runs_dir, checkpoint, suffix="cd")

    assert queue.active_thread_ids() == {"thread-ab", "thread-cd"}

    claimed = queue.claim_next(Platform.YOUTUBE_SHORTS, now=NOW + timedelta(minutes=1))
    assert claimed is not None
    # A leased candidate is still publishing, so its bytes are still owed.
    assert queue.active_thread_ids() == {"thread-ab", "thread-cd"}

    queue.mark_published(claimed.candidate_id, now=NOW + timedelta(minutes=2))

    assert queue.active_thread_ids() == {"thread-ab", "thread-cd"} - {
        claimed.thread_id
    }


def test_completed_inbox_handoff_promotes_drafted_candidate(tmp_path: Path) -> None:
    queue, runs_dir, checkpoint = _queue(tmp_path)
    candidate_id = _enqueue(queue, runs_dir, checkpoint, suffix="ab")
    claimed = queue.claim_next(Platform.YOUTUBE_SHORTS, now=NOW)
    assert claimed is not None
    # Reproduce a TikTok queue row without coupling this state transition test
    # to the destination-specific claim query.
    with queue._connection() as connection:
        connection.execute(
            """
            UPDATE approved_candidates
            SET destination_platform = ?, state = 'drafted'
            WHERE candidate_id = ?
            """,
            (Platform.TIKTOK.value, candidate_id),
        )

    assert queue.mark_inbox_published("thread-ab") is True
    assert queue.get_for_thread("thread-ab").state == "published"  # type: ignore[union-attr]


def test_expired_inbox_handoff_can_be_corrected_to_published(tmp_path: Path) -> None:
    queue, runs_dir, checkpoint = _queue(tmp_path)
    candidate_id = _enqueue(queue, runs_dir, checkpoint, suffix="ab")
    with queue._connection() as connection:
        connection.execute(
            """
            UPDATE approved_candidates
            SET destination_platform = ?, state = 'drafted'
            WHERE candidate_id = ?
            """,
            (Platform.TIKTOK.value, candidate_id),
        )

    assert queue.mark_inbox_expired("thread-ab") is True
    expired = queue.get_for_thread("thread-ab")
    assert expired is not None
    assert expired.state == "failed"
    assert queue.mark_inbox_published("thread-ab") is True
    assert queue.get_for_thread("thread-ab").state == "published"  # type: ignore[union-attr]


def test_failed_candidate_can_be_requeued_by_the_operator(tmp_path: Path) -> None:
    """A candidate whose stage failed for a fixed cause is retryable in place.

    Nothing else can move a candidate out of 'failed', so a run that died on a
    blocked publish stranded an approved render: the only way to publish it was
    to discover, render and review the whole clip again.
    """

    queue, runs_dir, checkpoint = _queue(tmp_path)
    candidate_id = _enqueue(queue, runs_dir, checkpoint, suffix="ab")
    claimed = queue.claim_next(Platform.YOUTUBE_SHORTS, now=NOW)
    assert claimed is not None
    queue.mark_failed(candidate_id, "stage_failed", now=NOW)
    assert queue.claim_next(Platform.YOUTUBE_SHORTS, now=NOW) is None

    requeued = queue.requeue_failed(candidate_id, now=NOW)

    assert requeued.state == "queued"
    again = queue.claim_next(Platform.YOUTUBE_SHORTS, now=NOW)
    assert again is not None
    assert again.candidate_id == candidate_id
    assert again.render_id == "render-ab"


@pytest.mark.parametrize("state", ["queued", "publishing", "published"])
def test_requeue_only_applies_to_a_failed_candidate(
    tmp_path: Path, state: str
) -> None:
    """Requeuing anything else would double-publish or race a live worker."""

    queue, runs_dir, checkpoint = _queue(tmp_path)
    candidate_id = _enqueue(queue, runs_dir, checkpoint, suffix="ab")
    if state in {"publishing", "published"}:
        assert queue.claim_next(Platform.YOUTUBE_SHORTS, now=NOW) is not None
    if state == "published":
        queue.mark_published(candidate_id, now=NOW)

    with pytest.raises(RuntimeError, match="failed"):
        queue.requeue_failed(candidate_id, now=NOW)


def test_failed_candidate_reconciles_to_published_after_an_out_of_band_retry(
    tmp_path: Path,
) -> None:
    """retry_publish.py publishes outside the queue, so the record must catch up.

    Without this the queue keeps saying 'failed' for a render that is live on
    the destination, which is the state every later report and dashboard reads.
    """

    queue, runs_dir, checkpoint = _queue(tmp_path)
    candidate_id = _enqueue(queue, runs_dir, checkpoint, suffix="ab")
    assert queue.claim_next(Platform.YOUTUBE_SHORTS, now=NOW) is not None
    queue.mark_failed(candidate_id, "stage_failed", now=NOW)

    reconciled = queue.reconcile_published(candidate_id, now=NOW)

    assert reconciled.state == "published"
    assert queue.get_for_thread("thread-ab").state == "published"


@pytest.mark.parametrize("state", ["queued", "publishing", "published"])
def test_reconcile_published_only_applies_to_a_failed_candidate(
    tmp_path: Path, state: str
) -> None:
    """Anything else is either owned by a live worker or already correct."""

    queue, runs_dir, checkpoint = _queue(tmp_path)
    candidate_id = _enqueue(queue, runs_dir, checkpoint, suffix="ab")
    if state in {"publishing", "published"}:
        assert queue.claim_next(Platform.YOUTUBE_SHORTS, now=NOW) is not None
    if state == "published":
        queue.mark_published(candidate_id, now=NOW)

    with pytest.raises(RuntimeError, match="failed"):
        queue.reconcile_published(candidate_id, now=NOW)


def test_a_draft_is_recorded_as_drafted_not_published(tmp_path: Path) -> None:
    """A draft reached the creator's drafts; nobody can see it as a post.

    Reporting it as 'published' let a queue record claim an audience the video
    does not have, and it was the only option before this state existed.
    """

    queue, runs_dir, checkpoint = _queue(tmp_path)
    candidate_id = _enqueue(queue, runs_dir, checkpoint, suffix="ab")
    assert queue.claim_next(Platform.YOUTUBE_SHORTS, now=NOW) is not None

    queue.mark_drafted(candidate_id, now=NOW)

    assert queue.get_for_thread("thread-ab").state == "drafted"
    # Terminal: the dispatcher must never pick a delivered draft up again.
    assert queue.claim_next(Platform.YOUTUBE_SHORTS, now=NOW) is None
    assert queue.queued_count(Platform.YOUTUBE_SHORTS) == 0


def test_failed_candidate_reconciles_to_drafted(tmp_path: Path) -> None:
    """retry_publish.py delivers drafts too, so catching up must say so."""

    queue, runs_dir, checkpoint = _queue(tmp_path)
    candidate_id = _enqueue(queue, runs_dir, checkpoint, suffix="ab")
    assert queue.claim_next(Platform.YOUTUBE_SHORTS, now=NOW) is not None
    queue.mark_failed(candidate_id, "stage_failed", now=NOW)

    assert queue.reconcile_drafted(candidate_id, now=NOW).state == "drafted"


def test_drafted_records_are_pruned_like_any_other_terminal_state(
    tmp_path: Path,
) -> None:
    queue, runs_dir, checkpoint = _queue(tmp_path)
    candidate_id = _enqueue(queue, runs_dir, checkpoint, suffix="ab")
    assert queue.claim_next(Platform.YOUTUBE_SHORTS, now=NOW) is not None
    queue.mark_drafted(candidate_id, now=NOW)

    queue.prune_expired(now=NOW + timedelta(days=90))

    assert queue.get_for_thread("thread-ab") is None


def test_a_queue_created_before_drafts_migrates_and_keeps_its_rows(
    tmp_path: Path,
) -> None:
    """SQLite cannot widen a CHECK in place, so the table has to be rebuilt."""

    queue, runs_dir, checkpoint = _queue(tmp_path)
    _enqueue(queue, runs_dir, checkpoint, suffix="ab")

    # Rewind that live queue to the pre-draft schema, rows and all, so the
    # migration runs against the shape a real deployment actually holds.
    legacy = sqlite3.connect(queue.path)
    legacy.execute("ALTER TABLE approved_candidates RENAME TO carried_over")
    legacy.execute(
        """
        CREATE TABLE approved_candidates (
            candidate_id TEXT PRIMARY KEY,
            thread_id TEXT NOT NULL,
            source_platform TEXT,
            source_key TEXT,
            destination_platform TEXT NOT NULL,
            render_id TEXT NOT NULL,
            content_sha256 TEXT NOT NULL,
            approval_sha256 TEXT NOT NULL,
            checkpoint_db TEXT NOT NULL,
            runs_dir TEXT NOT NULL,
            review_message_id INTEGER,
            state TEXT NOT NULL CHECK (
                state IN ('queued', 'publishing', 'published', 'failed', 'expired')
            ),
            attempts INTEGER NOT NULL DEFAULT 0,
            approved_at TEXT NOT NULL,
            lease_expires_at TEXT,
            last_error_type TEXT,
            updated_at TEXT NOT NULL,
            UNIQUE(thread_id),
            UNIQUE(destination_platform, content_sha256)
        )
        """
    )
    columns = ", ".join(
        str(row[1]) for row in legacy.execute("PRAGMA table_info(approved_candidates)")
    )
    legacy.execute(
        f"INSERT INTO approved_candidates ({columns}) "
        f"SELECT {columns} FROM carried_over"
    )
    legacy.execute("DROP TABLE carried_over")
    legacy.execute("PRAGMA user_version = 1")
    legacy.commit()
    legacy.close()

    migrated = CandidateQueue(
        Settings(
            mock_mode=True,
            candidate_queue_path=runs_dir / "candidate_queue.sqlite",
            _env_file=None,
        ),
        runs_dir=runs_dir,
    )

    # The history the old schema held survives the rebuild...
    survivor = migrated.get_for_thread("thread-ab")
    assert survivor is not None
    assert survivor.state == "queued"
    # ...the version marker moved on...
    assert migrated._schema_version(sqlite3.connect(migrated.path)) == SCHEMA_VERSION
    # ...and the widened constraint now accepts a draft.
    claimed = migrated.claim_next(Platform.YOUTUBE_SHORTS, now=NOW)
    assert claimed is not None
    migrated.mark_drafted(claimed.candidate_id, now=NOW)
    assert migrated.get_for_thread("thread-ab").state == "drafted"
