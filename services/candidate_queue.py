"""Durable, digest-bound queue for human-approved publication candidates."""

from __future__ import annotations

import hashlib
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

from config import Settings, get_settings
from models import Platform
from services.checkpoint_security import (
    dedicated_storage_path,
    ensure_dedicated_storage_directory,
    migrate_legacy_sqlite,
    secure_private_file,
)


_QUEUE_STATES = (
    "queued",
    "publishing",
    "published",
    "drafted",
    "failed",
    "expired",
)
#: Terminal states. A candidate here is finished and never claimed again.
_SETTLED_STATES = ("published", "drafted", "failed", "expired")
SCHEMA_VERSION = 2


@dataclass(frozen=True, slots=True)
class QueuedCandidate:
    """One approved checkpoint that may be resumed exactly once."""

    candidate_id: str
    thread_id: str
    source_platform: Platform
    source_key: str
    destination_platform: Platform
    render_id: str
    content_sha256: str
    approval_sha256: str
    checkpoint_db: Path
    runs_dir: Path
    review_message_id: int | None
    state: str
    attempts: int
    approved_at: datetime
    lease_expires_at: datetime | None


class CandidateQueue:
    """Transactional queue shared by preparation and publication workers."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        runs_dir: Path | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.requested_path = self._requested_path(self.settings, runs_dir)
        self.path = dedicated_storage_path(self.requested_path, "ledgers")
        self._prepare_database()

    @staticmethod
    def _requested_path(settings: Settings, runs_dir: Path | None) -> Path:
        raw_path = (
            runs_dir / "candidate_queue.sqlite"
            if runs_dir is not None
            else settings.candidate_queue_path
        ).expanduser()
        # Mock mode auto-approves, so keep machine-generated approvals in their
        # own queue instead of handing them to the live publication worker.
        if settings.use_mock_publisher:
            raw_path = raw_path.with_name(f"{raw_path.stem}.mock{raw_path.suffix}")
        return raw_path

    @staticmethod
    def storage_path(settings: Settings, runs_dir: Path | None = None) -> Path:
        """Return the protected queue location without creating or migrating it."""

        return dedicated_storage_path(
            CandidateQueue._requested_path(settings, runs_dir),
            "ledgers",
        )

    def enqueue(
        self,
        *,
        thread_id: str,
        source_platform: Platform,
        source_key: str,
        destination_platform: Platform,
        render_id: str,
        content_sha256: str,
        approval_sha256: str,
        checkpoint_db: Path,
        runs_dir: Path,
        review_message_id: int | None,
        now: datetime | None = None,
    ) -> QueuedCandidate:
        """Insert an approved checkpoint idempotently and return its record."""

        self._validate_identifier(thread_id, "thread_id")
        self._validate_source_key(source_key)
        self._validate_identifier(render_id, "render_id")
        self._validate_digest(content_sha256, "content_sha256")
        self._validate_digest(approval_sha256, "approval_sha256")
        if review_message_id is not None and review_message_id <= 0:
            raise ValueError("review_message_id must be positive")
        checkpoint_path = self._validated_local_path(
            checkpoint_db,
            allow_missing=True,
        )
        runs_path = self._validated_runs_directory(runs_dir)
        timestamp = self._utc(now).isoformat()
        candidate_id = hashlib.sha256(
            (
                f"{thread_id}\n{source_platform.value}\n{source_key}\n"
                f"{destination_platform.value}\n{render_id}\n"
                f"{content_sha256}\n{approval_sha256}"
            ).encode("utf-8")
        ).hexdigest()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO approved_candidates (
                    candidate_id, thread_id, source_platform, source_key,
                    destination_platform, render_id, content_sha256,
                    approval_sha256, checkpoint_db, runs_dir, review_message_id,
                    state, attempts, approved_at, lease_expires_at,
                    last_error_type, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', 0, ?, NULL, NULL, ?)
                ON CONFLICT DO NOTHING
                """,
                (
                    candidate_id,
                    thread_id,
                    source_platform.value,
                    source_key,
                    destination_platform.value,
                    render_id,
                    content_sha256,
                    approval_sha256,
                    str(checkpoint_path),
                    str(runs_path),
                    review_message_id,
                    timestamp,
                    timestamp,
                ),
            )
            row = connection.execute(
                "SELECT * FROM approved_candidates WHERE candidate_id = ?",
                (candidate_id,),
            ).fetchone()
            duplicate_source = None
            if row is None:
                duplicate_source = connection.execute(
                    """
                    SELECT candidate_id
                    FROM approved_candidates
                    WHERE source_platform = ? AND source_key = ?
                      AND destination_platform = ?
                      AND state IN ('queued', 'publishing')
                    LIMIT 1
                    """,
                    (
                        source_platform.value,
                        source_key,
                        destination_platform.value,
                    ),
                ).fetchone()
            connection.commit()
        if row is None:
            if duplicate_source is not None:
                raise ValueError("source is already queued for this destination")
            raise RuntimeError("approved candidate could not be persisted")
        candidate = self._candidate(row)
        if (
            candidate.thread_id != thread_id
            or candidate.source_platform != source_platform
            or candidate.source_key != source_key
            or candidate.content_sha256 != content_sha256
            or candidate.approval_sha256 != approval_sha256
        ):
            raise RuntimeError("candidate queue idempotency record does not match")
        return candidate

    def claim_next(
        self,
        destination_platform: Platform,
        *,
        now: datetime | None = None,
        lease_seconds: int = 1_800,
    ) -> QueuedCandidate | None:
        """Atomically lease the oldest approved candidate for publication."""

        if not 60 <= lease_seconds <= 14_400:
            raise ValueError("candidate lease must be between 60 and 14400 seconds")
        instant = self._utc(now)
        lease_expires = instant + timedelta(seconds=lease_seconds)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE approved_candidates
                SET state = 'queued', lease_expires_at = NULL,
                    last_error_type = 'expired_lease_recovered', updated_at = ?
                WHERE state = 'publishing' AND lease_expires_at <= ?
                """,
                (instant.isoformat(), instant.isoformat()),
            )
            row = connection.execute(
                """
                SELECT * FROM approved_candidates
                WHERE destination_platform = ? AND state = 'queued'
                ORDER BY approved_at ASC, candidate_id ASC
                LIMIT 1
                """,
                (destination_platform.value,),
            ).fetchone()
            if row is None:
                connection.commit()
                return None
            cursor = connection.execute(
                """
                UPDATE approved_candidates
                SET state = 'publishing', attempts = attempts + 1,
                    lease_expires_at = ?, last_error_type = NULL, updated_at = ?
                WHERE candidate_id = ? AND state = 'queued'
                """,
                (
                    lease_expires.isoformat(),
                    instant.isoformat(),
                    row["candidate_id"],
                ),
            )
            if cursor.rowcount != 1:
                connection.rollback()
                return None
            claimed = connection.execute(
                "SELECT * FROM approved_candidates WHERE candidate_id = ?",
                (row["candidate_id"],),
            ).fetchone()
            connection.commit()
        return self._candidate(claimed)

    def get_for_thread(self, thread_id: str) -> QueuedCandidate | None:
        self._validate_identifier(thread_id, "thread_id")
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT * FROM approved_candidates
                WHERE thread_id = ?
                ORDER BY approved_at DESC
                LIMIT 1
                """,
                (thread_id,),
            ).fetchone()
        return self._candidate(row) if row is not None else None

    def queued_count(self, destination_platform: Platform) -> int:
        """Count approved candidates available or actively publishing."""

        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT COUNT(*) AS total
                FROM approved_candidates
                WHERE destination_platform = ?
                  AND state IN ('queued', 'publishing')
                """,
                (destination_platform.value,),
            ).fetchone()
        return int(row["total"]) if row is not None else 0

    def active_thread_ids(self) -> set[str]:
        """Return threads whose bytes are still owed to a pending publication."""

        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT thread_id
                FROM approved_candidates
                WHERE state IN ('queued', 'publishing')
                """
            ).fetchall()
        return {str(row["thread_id"]) for row in rows}

    def mark_inbox_published(self, thread_id: str) -> bool:
        """Promote a TikTok Inbox handoff after the provider confirms a post."""

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                UPDATE approved_candidates
                SET state = 'published', lease_expires_at = NULL,
                    last_error_type = NULL, updated_at = ?
                WHERE thread_id = ? AND destination_platform = ?
                  AND (
                    state = 'drafted'
                    OR (state = 'failed' AND last_error_type = 'operator_handoff_expired')
                  )
                """,
                (
                    self._utc(datetime.now(timezone.utc)).isoformat(),
                    thread_id,
                    Platform.TIKTOK.value,
                ),
            )
            connection.commit()
        return cursor.rowcount == 1

    def mark_inbox_failed(self, thread_id: str, error_type: str) -> bool:
        """Settle a queued Inbox handoff when TikTok later reports FAILED."""

        normalized = error_type.strip()[:128]
        if not normalized:
            raise ValueError("candidate failure requires an error type")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                UPDATE approved_candidates
                SET state = 'failed', lease_expires_at = NULL,
                    last_error_type = ?, updated_at = ?
                WHERE thread_id = ? AND destination_platform = ?
                  AND (
                    state = 'drafted'
                    OR (state = 'failed' AND last_error_type = 'operator_handoff_expired')
                  )
                """,
                (
                    normalized,
                    self._utc(datetime.now(timezone.utc)).isoformat(),
                    thread_id,
                    Platform.TIKTOK.value,
                ),
            )
            connection.commit()
        return cursor.rowcount == 1

    def mark_inbox_expired(self, thread_id: str) -> bool:
        """Close an abandoned handoff without claiming a publish outcome."""

        return self.mark_inbox_failed(thread_id, "operator_handoff_expired")

    def queued_source_keys(
        self,
        *,
        source_platform: Platform,
        destination_platform: Platform,
    ) -> set[str]:
        """Return source identities already approved or being published."""

        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT source_key
                FROM approved_candidates
                WHERE source_platform = ? AND destination_platform = ?
                  AND state IN ('queued', 'publishing')
                """,
                (source_platform.value, destination_platform.value),
            ).fetchall()
        return {
            str(row["source_key"])
            for row in rows
            if row["source_key"] is not None
        }

    def mark_published(
        self,
        candidate_id: str,
        *,
        now: datetime | None = None,
    ) -> None:
        self._finish(candidate_id, "published", None, now=now)

    def mark_drafted(
        self,
        candidate_id: str,
        *,
        now: datetime | None = None,
    ) -> None:
        """Record that the upload reached the creator's drafts, not an audience.

        A draft is terminal for this queue - the upload happened, and retrying
        puts a second copy of the same clip in the drafts - but it is not a
        publication. Only the creator can turn it into a post, so counting it as
        'published' credits the run with an audience the video does not have.
        """

        self._finish(candidate_id, "drafted", None, now=now)

    def mark_failed(
        self,
        candidate_id: str,
        error_type: str,
        *,
        now: datetime | None = None,
    ) -> None:
        normalized = error_type.strip()[:128]
        if not normalized:
            raise ValueError("candidate failure requires an error type")
        self._finish(candidate_id, "failed", normalized, now=now)

    def requeue_failed(
        self,
        candidate_id: str,
        *,
        now: datetime | None = None,
    ) -> QueuedCandidate:
        """Return one failed candidate to the queue once its cause is fixed.

        'failed' was terminal, so a candidate that died on a cause outside the
        clip - a blocked publish gate, an expired token - stranded an approved
        render. Recovering it meant discovering, rendering and reviewing the
        whole video again, which is the expense the queue exists to protect.

        Only 'failed' is retryable. 'queued' is already waiting, 'publishing' is
        owned by a live worker, and 'published' would post a second copy.
        """

        return self._transition_from_failed(candidate_id, "queued", now=now)

    def reconcile_published(
        self,
        candidate_id: str,
        *,
        now: datetime | None = None,
    ) -> QueuedCandidate:
        """Record that a failed candidate's render did reach the destination.

        retry_publish.py publishes straight from the checkpoint, outside the
        queue, so a candidate can be sitting at 'failed' while its video is live.
        Every later report reads this record, so leaving it stale makes the queue
        contradict the publish ledger.

        Only 'failed' can be reconciled. 'queued' and 'publishing' are still
        owned by the dispatcher, and 'published' is already correct.
        """

        return self._transition_from_failed(candidate_id, "published", now=now)

    def reconcile_drafted(
        self,
        candidate_id: str,
        *,
        now: datetime | None = None,
    ) -> QueuedCandidate:
        """Record that a failed candidate's render did reach the creator drafts.

        The draft counterpart of reconcile_published: retry_publish.py delivers
        drafts too, and the queue record has to say which of the two happened.
        """

        return self._transition_from_failed(candidate_id, "drafted", now=now)

    def _transition_from_failed(
        self,
        candidate_id: str,
        state: str,
        *,
        now: datetime | None = None,
    ) -> QueuedCandidate:
        """Move a terminal 'failed' candidate to another state, or refuse."""

        timestamp = self._utc(now).isoformat()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                UPDATE approved_candidates
                SET state = ?, lease_expires_at = NULL,
                    last_error_type = NULL, updated_at = ?
                WHERE candidate_id = ? AND state = 'failed'
                """,
                (state, timestamp, candidate_id),
            )
            if cursor.rowcount != 1:
                connection.rollback()
                raise RuntimeError("no failed candidate matches this identifier")
            row = connection.execute(
                "SELECT * FROM approved_candidates WHERE candidate_id = ?",
                (candidate_id,),
            ).fetchone()
            connection.commit()
        return self._candidate(row)

    def prune_expired(
        self,
        *,
        now: datetime | None = None,
        retention_days: int | None = None,
    ) -> int:
        """Expire old queued backups and remove old terminal records."""

        days = retention_days or self.settings.candidate_queue_retention_days
        if not 1 <= days <= 365:
            raise ValueError("candidate retention must be between 1 and 365 days")
        cutoff = self._utc(now) - timedelta(days=days)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            expired = connection.execute(
                """
                UPDATE approved_candidates
                SET state = 'expired', lease_expires_at = NULL, updated_at = ?
                WHERE state = 'queued' AND approved_at < ?
                """,
                (self._utc(now).isoformat(), cutoff.isoformat()),
            ).rowcount
            connection.execute(
                """
                DELETE FROM approved_candidates
                WHERE state IN ('published', 'drafted', 'failed', 'expired')
                  AND updated_at < ?
                """,
                (cutoff.isoformat(),),
            )
            connection.commit()
        return int(expired)

    def _finish(
        self,
        candidate_id: str,
        state: str,
        error_type: str | None,
        *,
        now: datetime | None,
    ) -> None:
        if state not in _QUEUE_STATES:
            raise ValueError("candidate queue state is invalid")
        self._validate_digest(candidate_id, "candidate_id")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                UPDATE approved_candidates
                SET state = ?, lease_expires_at = NULL,
                    last_error_type = ?, updated_at = ?
                WHERE candidate_id = ? AND state = 'publishing'
                """,
                (
                    state,
                    error_type,
                    self._utc(now).isoformat(),
                    candidate_id,
                ),
            )
            if cursor.rowcount != 1:
                connection.rollback()
                raise RuntimeError("candidate is not held for publication")
            connection.commit()

    def _prepare_database(self) -> None:
        ensure_dedicated_storage_directory(self.requested_path.parent, "ledgers")
        migrate_legacy_sqlite(self.requested_path, self.path, category="ledgers")
        secure_private_file(self.path, category="ledgers")
        with self._connection() as connection:
            if self._schema_version(connection) == SCHEMA_VERSION:
                return
            connection.execute("BEGIN IMMEDIATE")
            if self._schema_version(connection) == SCHEMA_VERSION:
                connection.rollback()
                return
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS approved_candidates (
                    candidate_id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL,
                    source_platform TEXT NOT NULL,
                    source_key TEXT NOT NULL,
                    destination_platform TEXT NOT NULL,
                    render_id TEXT NOT NULL,
                    content_sha256 TEXT NOT NULL,
                    approval_sha256 TEXT NOT NULL,
                    checkpoint_db TEXT NOT NULL,
                    runs_dir TEXT NOT NULL,
                    review_message_id INTEGER,
                    state TEXT NOT NULL CHECK (
                        state IN (
                            'queued', 'publishing', 'published', 'drafted',
                            'failed', 'expired'
                        )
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
            # Columns first, so a rebuild copies the full set; indexes after,
            # because dropping the old table takes its indexes with it.
            self._ensure_source_identity_columns(connection)
            self._ensure_drafted_state(connection)
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS approved_candidate_ready_idx
                ON approved_candidates(destination_platform, state, approved_at)
                """
            )
            connection.execute("DROP INDEX IF EXISTS approved_candidate_source_idx")
            connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS approved_candidate_source_idx
                ON approved_candidates(
                    source_platform, source_key, destination_platform
                )
                WHERE source_platform IS NOT NULL AND source_key IS NOT NULL
                  AND state IN ('queued', 'publishing')
                """
            )
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            connection.commit()

    @staticmethod
    def _schema_version(connection: sqlite3.Connection) -> int:
        """Read the migration marker that keeps readers off the write path."""

        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        # Every version up to the current one is an upgrade this code can carry
        # out; anything above it was written by a newer build than this one.
        if version > SCHEMA_VERSION:
            raise RuntimeError(f"unsupported candidate queue schema: {version}")
        return version

    @staticmethod
    def _ensure_drafted_state(connection: sqlite3.Connection) -> None:
        """Widen an older CHECK constraint so it accepts the drafted state.

        SQLite cannot alter a CHECK in place, so a queue created before drafts
        existed has to be rebuilt. Rows are copied by name and the swap runs
        inside the caller's transaction, so a failure leaves the original table
        untouched rather than half-migrated. Indexes are recreated by the
        caller, because dropping the old table drops them too.
        """

        definition = connection.execute(
            """
            SELECT sql FROM sqlite_master
            WHERE type = 'table' AND name = 'approved_candidates'
            """
        ).fetchone()
        if definition is None or "'drafted'" in str(definition["sql"]):
            return

        columns = ", ".join(
            str(row["name"])
            for row in connection.execute("PRAGMA table_info(approved_candidates)")
        )
        connection.execute(
            "ALTER TABLE approved_candidates RENAME TO approved_candidates_old"
        )
        connection.execute(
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
                    state IN (
                        'queued', 'publishing', 'published', 'drafted',
                        'failed', 'expired'
                    )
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
        connection.execute(
            f"INSERT INTO approved_candidates ({columns}) "
            f"SELECT {columns} FROM approved_candidates_old"
        )
        connection.execute("DROP TABLE approved_candidates_old")

    @staticmethod
    def _ensure_source_identity_columns(connection: sqlite3.Connection) -> None:
        """Migrate queues created before source-aware backup deduplication."""

        columns = {
            str(row["name"])
            for row in connection.execute(
                "PRAGMA table_info(approved_candidates)"
            ).fetchall()
        }
        if "source_platform" not in columns:
            connection.execute(
                "ALTER TABLE approved_candidates ADD COLUMN source_platform TEXT"
            )
        if "source_key" not in columns:
            connection.execute(
                "ALTER TABLE approved_candidates ADD COLUMN source_key TEXT"
            )
        connection.execute(
            """
            DELETE FROM approved_candidates
            WHERE source_platform IS NULL OR source_key IS NULL
            """
        )

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        self._tighten_sidecar_permissions()
        connection = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 30000")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = FULL")
        try:
            yield connection
        finally:
            connection.close()
            self._tighten_sidecar_permissions()

    def _tighten_sidecar_permissions(self) -> None:
        secure_private_file(self.path, category="ledgers")
        for suffix in ("-wal", "-shm"):
            secure_private_file(Path(f"{self.path}{suffix}"), category="ledgers")

    @staticmethod
    def _candidate(row: sqlite3.Row) -> QueuedCandidate:
        lease = row["lease_expires_at"]
        return QueuedCandidate(
            candidate_id=str(row["candidate_id"]),
            thread_id=str(row["thread_id"]),
            source_platform=Platform(str(row["source_platform"])),
            source_key=str(row["source_key"]),
            destination_platform=Platform(str(row["destination_platform"])),
            render_id=str(row["render_id"]),
            content_sha256=str(row["content_sha256"]),
            approval_sha256=str(row["approval_sha256"]),
            checkpoint_db=Path(str(row["checkpoint_db"])),
            runs_dir=Path(str(row["runs_dir"])),
            review_message_id=(
                int(row["review_message_id"])
                if row["review_message_id"] is not None
                else None
            ),
            state=str(row["state"]),
            attempts=int(row["attempts"]),
            approved_at=datetime.fromisoformat(str(row["approved_at"])),
            lease_expires_at=datetime.fromisoformat(str(lease)) if lease else None,
        )

    @staticmethod
    def _validate_identifier(value: str, name: str) -> None:
        if not 1 <= len(value) <= 300 or any(character.isspace() for character in value):
            raise ValueError(f"{name} is invalid")

    @staticmethod
    def _validate_source_key(value: str) -> None:
        if not 3 <= len(value) <= 2_048 or ":" not in value:
            raise ValueError("source_key is invalid")
        if any(character in "\r\n\x00" for character in value):
            raise ValueError("source_key is invalid")

    @staticmethod
    def _validate_digest(value: str, name: str) -> None:
        if len(value) != 64 or any(character not in "0123456789abcdef" for character in value):
            raise ValueError(f"{name} must be a lowercase SHA-256 digest")

    @staticmethod
    def _validated_local_path(path: Path, *, allow_missing: bool) -> Path:
        expanded = path.expanduser()
        if expanded.is_symlink() or expanded.parent.is_symlink():
            raise ValueError("candidate checkpoint path cannot use symlinks")
        resolved = expanded.resolve(strict=not allow_missing)
        if resolved == Path(resolved.anchor):
            raise ValueError("candidate checkpoint path must name a file")
        return resolved

    @staticmethod
    def _validated_runs_directory(path: Path) -> Path:
        expanded = path.expanduser()
        if expanded.is_symlink():
            raise ValueError("candidate runs directory cannot be a symlink")
        resolved = expanded.resolve(strict=True)
        if not resolved.is_dir():
            raise ValueError("candidate runs directory is not a directory")
        return resolved

    @staticmethod
    def _utc(value: datetime | None) -> datetime:
        instant = value or datetime.now(timezone.utc)
        if instant.tzinfo is None:
            raise ValueError("candidate queue timestamps must be timezone-aware")
        return instant.astimezone(timezone.utc)
