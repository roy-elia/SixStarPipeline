"""Private registry linking Telegram review messages to rendered assets."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Literal

from pydantic import Field

from config import Settings, get_settings
from models import Platform, StrictSchema
from services.checkpoint_security import (
    dedicated_storage_path,
    ensure_dedicated_storage_directory,
    migrate_legacy_sqlite,
    secure_private_file,
)


#: 'drafted' is deliberately not a kind of 'published'. A draft reached the
#: creator's drafts and only they can turn it into a post, so folding the two
#: together would credit a review with an audience the video does not have.
ReviewStatus = Literal[
    "pending",
    "queued",
    "published",
    "drafted",
    "rejected",
    "failed",
    "expired",
    "superseded",
]
_REVIEW_STATUSES = frozenset(
    (
        "pending",
        "queued",
        "published",
        "drafted",
        "rejected",
        "failed",
        "expired",
        "superseded",
    )
)
DEFAULT_STALE_REVIEW_AGE = timedelta(hours=24)
TRANSPORT_SUCCESS_WRITE_INTERVAL = timedelta(minutes=1)


class TelegramReviewLink(StrictSchema):
    """Metadata needed to scope a Telegram reply to one rendered asset."""

    message_id: int = Field(..., gt=0)
    thread_id: str = Field(..., min_length=1, max_length=200)
    render_id: str = Field(..., min_length=1, max_length=200)
    content_sha256: str = Field(..., pattern=r"^[0-9a-f]{64}$")
    approved: bool
    status: ReviewStatus = "pending"
    source_platform: Platform
    destination_platform: Platform
    origin_account: str | None = Field(default=None, max_length=200)
    source_id: str | None = Field(default=None, max_length=300)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class TelegramReviewRegistry:
    """Concurrency-safe private SQLite store for Telegram review links."""

    def __init__(self, path: Path) -> None:
        self.requested_path = path.expanduser().absolute()
        self.path = dedicated_storage_path(self.requested_path, "telegram-reviews")
        self._prepare_database()

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> "TelegramReviewRegistry":
        resolved = settings or get_settings()
        return cls(resolved.telegram_review_registry_path)

    def register(self, link: TelegramReviewLink) -> None:
        """Insert or refresh the link for a Telegram review message."""

        normalized = TelegramReviewLink.model_validate(link)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    """
                    UPDATE telegram_review_links SET status = 'superseded'
                    WHERE thread_id = ? AND message_id != ? AND status = 'pending'
                    """,
                    (normalized.thread_id, normalized.message_id),
                )
                connection.execute(
                    """
                    INSERT INTO telegram_review_links (
                        message_id, thread_id, render_id, content_sha256, approved,
                        status, source_platform, destination_platform, origin_account,
                        source_id, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(message_id) DO UPDATE SET
                        thread_id = excluded.thread_id,
                        render_id = excluded.render_id,
                        content_sha256 = excluded.content_sha256,
                        approved = excluded.approved,
                        status = excluded.status,
                        source_platform = excluded.source_platform,
                        destination_platform = excluded.destination_platform,
                        origin_account = excluded.origin_account,
                        source_id = excluded.source_id,
                        created_at = excluded.created_at
                    """,
                    (
                        normalized.message_id,
                        normalized.thread_id,
                        normalized.render_id,
                        normalized.content_sha256,
                        int(normalized.approved),
                        normalized.status,
                        normalized.source_platform.value,
                        normalized.destination_platform.value,
                        normalized.origin_account,
                        normalized.source_id,
                        normalized.created_at.astimezone(timezone.utc).isoformat(),
                    ),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def get(self, message_id: int) -> TelegramReviewLink | None:
        """Return the link for a Telegram message, if it is registered."""

        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM telegram_review_links WHERE message_id = ?",
                (message_id,),
            ).fetchone()
        if row is None:
            return None
        return self._link(row)

    @staticmethod
    def _link(row: sqlite3.Row) -> "TelegramReviewLink":
        return TelegramReviewLink(
            message_id=int(row["message_id"]),
            thread_id=str(row["thread_id"]),
            render_id=str(row["render_id"]),
            content_sha256=str(row["content_sha256"]),
            approved=bool(row["approved"]),
            status=str(row["status"]),
            source_platform=Platform(str(row["source_platform"])),
            destination_platform=Platform(str(row["destination_platform"])),
            origin_account=row["origin_account"],
            source_id=row["source_id"],
            created_at=datetime.fromisoformat(str(row["created_at"])),
        )

    def update_status(self, message_id: int, status: ReviewStatus) -> None:
        """Update the terminal state without changing the asset identity."""

        if status not in _REVIEW_STATUSES:
            raise ValueError("unsupported Telegram review status")
        with self._connection() as connection:
            cursor = connection.execute(
                "UPDATE telegram_review_links SET status = ? WHERE message_id = ?",
                (status, message_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("Telegram review message is not registered")

    def reconcile_terminal_threads(self, terminal_stages: dict[str, str]) -> int:
        """Settle pending links for runs whose audit snapshot is terminal.

        A revision can leave an older review message behind, and a killed worker
        can miss the normal registry update entirely. The audit snapshot is the
        durable run outcome; a newer non-pending link makes the old message
        superseded, otherwise the terminal run stage supplies its final status.
        """

        stage_status: dict[str, ReviewStatus] = {
            "published": "published",
            "rejected": "rejected",
            "failed": "failed",
        }
        normalized = {
            thread_id: stage_status[stage]
            for thread_id, stage in terminal_stages.items()
            if thread_id and stage in stage_status
        }
        if not normalized:
            return 0
        reconciled = 0
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                for thread_id, status in normalized.items():
                    replacement = connection.execute(
                        """
                        SELECT 1 FROM telegram_review_links
                        WHERE thread_id = ? AND status != 'pending'
                        LIMIT 1
                        """,
                        (thread_id,),
                    ).fetchone()
                    cursor = connection.execute(
                        """
                        UPDATE telegram_review_links SET status = ?
                        WHERE thread_id = ? AND status = 'pending'
                        """,
                        (
                            "superseded" if replacement is not None else status,
                            thread_id,
                        ),
                    )
                    reconciled += cursor.rowcount
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return reconciled

    def status_counts(
        self,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> dict[str, int]:
        """Count review outcomes, over a half-open UTC window or over everything."""

        clauses: list[str] = []
        parameters: list[str] = []
        for bound, comparison in ((since, ">="), (until, "<")):
            if bound is None:
                continue
            if bound.tzinfo is None:
                raise ValueError("status counts require timezone-aware bounds")
            clauses.append(f"created_at {comparison} ?")
            parameters.append(bound.astimezone(timezone.utc).isoformat())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connection() as connection:
            rows = connection.execute(
                f"""
                SELECT status, COUNT(*) AS total FROM telegram_review_links
                {where}
                GROUP BY status
                """,
                tuple(parameters),
            ).fetchall()
        return {str(row["status"]): int(row["total"]) for row in rows}

    def attention_summary(
        self,
        *,
        now: datetime | None = None,
        stale_after: timedelta = DEFAULT_STALE_REVIEW_AGE,
    ) -> dict[str, int]:
        """Count reviews that still need a person, including stale approvals."""

        instant = now or datetime.now(timezone.utc)
        if instant.tzinfo is None:
            raise ValueError("review attention timestamps must be timezone-aware")
        if stale_after.total_seconds() <= 0:
            raise ValueError("stale review age must be positive")
        threshold = (instant.astimezone(timezone.utc) - stale_after).isoformat()
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT
                    SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending,
                    SUM(CASE WHEN status = 'pending' AND created_at <= ?
                        THEN 1 ELSE 0 END) AS stale_pending,
                    SUM(CASE WHEN status = 'drafted' THEN 1 ELSE 0 END) AS drafted
                FROM telegram_review_links
                """,
                (threshold,),
            ).fetchone()
        return {
            "pending": int(row["pending"] or 0) if row is not None else 0,
            "stale_pending": (
                int(row["stale_pending"] or 0) if row is not None else 0
            ),
            "drafted": int(row["drafted"] or 0) if row is not None else 0,
        }

    def attention_links(self, *, limit: int = 10) -> list["TelegramReviewLink"]:
        """Return actionable reviews oldest first for the operator action center."""

        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM telegram_review_links
                WHERE status IN ('pending', 'drafted')
                ORDER BY CASE status WHEN 'drafted' THEN 0 ELSE 1 END,
                         created_at ASC
                LIMIT ?
                """,
                (max(1, min(limit, 100)),),
            ).fetchall()
        return [self._link(row) for row in rows]

    def pending_links(self, *, limit: int = 1_000) -> list["TelegramReviewLink"]:
        """Return pending review cards oldest first for maintenance."""

        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM telegram_review_links
                WHERE status = 'pending'
                ORDER BY created_at ASC LIMIT ?
                """,
                (max(1, min(limit, 10_000)),),
            ).fetchall()
        return [self._link(row) for row in rows]

    def expire_pending_before(
        self,
        before: datetime,
        *,
        apply: bool = False,
    ) -> list["TelegramReviewLink"]:
        """Preview or expire abandoned pending cards before a UTC cutoff.

        The default is deliberately read-only. Expiration removes a card from
        the action queue, so a caller must opt in after reviewing the exact list.
        """

        if before.tzinfo is None:
            raise ValueError("review expiration cutoff must be timezone-aware")
        threshold = before.astimezone(timezone.utc).isoformat()
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM telegram_review_links
                WHERE status = 'pending' AND created_at <= ?
                ORDER BY created_at ASC
                """,
                (threshold,),
            ).fetchall()
            links = [self._link(row) for row in rows]
            if apply and links:
                connection.execute(
                    """
                    UPDATE telegram_review_links SET status = 'expired'
                    WHERE status = 'pending' AND created_at <= ?
                    """,
                    (threshold,),
                )
        return links

    def links_by_render_reference(
        self,
        reference: str,
        *,
        limit: int = 5,
    ) -> list["TelegramReviewLink"]:
        """Resolve the short handle an operator types off a notification.

        An exact render id wins outright. Otherwise every render containing the
        reference comes back, so a caller that gets more than one can ask which
        was meant instead of acting on the wrong video.
        """

        normalized = reference.strip().casefold()
        if not normalized:
            return []
        with self._connection() as connection:
            exact = connection.execute(
                "SELECT * FROM telegram_review_links WHERE lower(render_id) = ?",
                (normalized,),
            ).fetchall()
            rows = exact or connection.execute(
                """
                SELECT * FROM telegram_review_links
                WHERE instr(lower(render_id), ?) > 0
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (normalized, max(1, limit)),
            ).fetchall()
        return [self._link(row) for row in rows]

    def record_request(self, instruction: dict[str, str]) -> int:
        """Durably record a requested action for another process to carry out."""

        action = instruction.get("action")
        if not action:
            raise ValueError("a command request needs an action")
        with self._connection() as connection:
            cursor = connection.execute(
                """
                INSERT INTO telegram_command_requests
                    (action, video_id, query, requested_at)
                VALUES (?, ?, ?, ?)
                """,
                (
                    str(action),
                    instruction.get("video_id"),
                    instruction.get("query"),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
        return int(cursor.lastrowid)

    def pending_requests(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """Return requests nothing has carried out yet, oldest first."""

        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM telegram_command_requests
                WHERE consumed_at IS NULL
                ORDER BY id ASC
                LIMIT ?
                """,
                (max(1, limit),),
            ).fetchall()
        return [dict(row) for row in rows]

    def mark_request_consumed(self, request_id: int) -> None:
        """Close out a request so it is not carried out twice."""

        with self._connection() as connection:
            connection.execute(
                "UPDATE telegram_command_requests SET consumed_at = ? WHERE id = ?",
                (datetime.now(timezone.utc).isoformat(), request_id),
            )

    def rejected_source_keys(
        self,
        *,
        source_platform: Platform,
        destination_platform: Platform,
        since: datetime,
    ) -> set[str]:
        """Return canonical source keys the reviewer turned down on this route.

        A clip counts as turned down when its most recent review on this route
        since ``since`` was a no. Reading only the final run status missed most
        of them: a revision round marks the earlier message superseded, so a
        "Wrong clip" press followed by an approved replacement left no trace of
        the clip that was refused, and it came straight back on the next cycle.
        The latest review wins so a clip that was refused once for its title and
        then approved after the fix is not retired with it.
        """

        if since.tzinfo is None:
            raise ValueError("since must be timezone-aware")
        threshold = since.astimezone(timezone.utc).isoformat()
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT source_id, approved, status FROM telegram_review_links
                WHERE source_platform = ? AND destination_platform = ?
                  AND source_id IS NOT NULL AND created_at >= ?
                ORDER BY created_at ASC, message_id ASC
                """,
                (
                    source_platform.value,
                    destination_platform.value,
                    threshold,
                ),
            ).fetchall()
        latest: dict[str, bool] = {}
        for row in rows:
            source_id = str(row["source_id"]).strip()
            if not source_id:
                continue
            latest[source_id.casefold()] = (
                not bool(row["approved"]) or row["status"] == "rejected"
            )
        return {
            f"{source_platform.value}:{source_id}"
            for source_id, refused in latest.items()
            if refused
        }

    def cursor(self) -> int | None:
        """Return the next Telegram update offset consumed by the feedback worker."""

        with self._connection() as connection:
            row = connection.execute(
                "SELECT value FROM telegram_review_state WHERE key = 'update_offset'"
            ).fetchone()
        return int(row["value"]) if row is not None else None

    def advance_cursor(self, next_offset: int) -> None:
        """Persist the next Telegram update offset atomically.

        The offset is shared by the approval wait and the feedback worker, and
        Telegram deletes every update below it. A rewind therefore recovers
        nothing and only makes the next consumer re-handle what the other
        already did, so the move is clamped here rather than trusted from two
        call sites.
        """

        if next_offset < 0:
            raise ValueError("Telegram update offset cannot be negative")
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO telegram_review_state (key, value) VALUES ('update_offset', ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = MAX(CAST(value AS INTEGER), CAST(excluded.value AS INTEGER))
                """,
                (str(next_offset),),
            )

    def record_transport_failure(
        self,
        reason_code: str,
        *,
        now: datetime | None = None,
    ) -> None:
        """Persist a bounded Telegram polling failure for Operations."""

        instant = now or datetime.now(timezone.utc)
        if instant.tzinfo is None:
            raise ValueError("Telegram transport timestamps must be timezone-aware")
        reason = reason_code.strip().casefold()[:40]
        if not reason or not all(character.isalnum() or character == "_" for character in reason):
            reason = "transport_error"
        state = self.transport_health()
        payload = {
            "last_successful_poll_at": state["last_successful_poll_at"],
            "last_failure_at": instant.astimezone(timezone.utc).isoformat(),
            "consecutive_failures": int(state["consecutive_failures"]) + 1,
            "reason_code": reason,
        }
        self._set_state("transport_health", json.dumps(payload, sort_keys=True))

    def record_transport_success(self, *, now: datetime | None = None) -> None:
        """Reset the failure streak after a successful Telegram poll."""

        instant = now or datetime.now(timezone.utc)
        if instant.tzinfo is None:
            raise ValueError("Telegram transport timestamps must be timezone-aware")
        state = self.transport_health()
        last_successful = state["last_successful_poll_at"]
        try:
            prior_success = (
                datetime.fromisoformat(str(last_successful))
                if last_successful is not None
                else None
            )
        except ValueError:
            prior_success = None
        if (
            int(state["consecutive_failures"]) == 0
            and prior_success is not None
            and instant.astimezone(timezone.utc)
            - prior_success.astimezone(timezone.utc)
            < TRANSPORT_SUCCESS_WRITE_INTERVAL
        ):
            return
        payload = {
            "last_successful_poll_at": instant.astimezone(timezone.utc).isoformat(),
            "last_failure_at": state["last_failure_at"],
            "consecutive_failures": 0,
            "reason_code": "ready",
        }
        self._set_state("transport_health", json.dumps(payload, sort_keys=True))

    def transport_health(self) -> dict[str, object]:
        """Return the secret-free state of Telegram update polling."""

        with self._connection() as connection:
            row = connection.execute(
                "SELECT value FROM telegram_review_state WHERE key = 'transport_health'"
            ).fetchone()
        try:
            payload = json.loads(str(row["value"])) if row is not None else {}
        except (json.JSONDecodeError, TypeError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        failures = payload.get("consecutive_failures")
        return {
            "last_successful_poll_at": (
                str(payload["last_successful_poll_at"])
                if payload.get("last_successful_poll_at")
                else None
            ),
            "last_failure_at": (
                str(payload["last_failure_at"])
                if payload.get("last_failure_at")
                else None
            ),
            "consecutive_failures": (
                max(0, failures)
                if isinstance(failures, int) and not isinstance(failures, bool)
                else 0
            ),
            "reason_code": str(payload.get("reason_code") or "unknown")[:40],
        }

    def _set_state(self, key: str, value: str) -> None:
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO telegram_review_state (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )

    def _prepare_database(self) -> None:
        ensure_dedicated_storage_directory(self.requested_path.parent, "telegram-reviews")
        migrate_legacy_sqlite(self.requested_path, self.path, category="telegram-reviews")
        secure_private_file(self.path, category="telegram-reviews")
        with self._connection() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS telegram_review_links (
                    message_id INTEGER PRIMARY KEY,
                    thread_id TEXT NOT NULL,
                    render_id TEXT NOT NULL,
                    content_sha256 TEXT NOT NULL,
                    approved INTEGER NOT NULL CHECK (approved IN (0, 1)),
                    status TEXT NOT NULL,
                    source_platform TEXT NOT NULL,
                    destination_platform TEXT NOT NULL,
                    origin_account TEXT,
                    source_id TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS telegram_review_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS telegram_command_requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    action TEXT NOT NULL,
                    video_id TEXT,
                    query TEXT,
                    requested_at TEXT NOT NULL,
                    consumed_at TEXT
                )
                """
            )

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        secure_private_file(self.path, category="telegram-reviews")
        connection = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA busy_timeout = 30000")
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = FULL")
            yield connection
        finally:
            connection.close()
            for suffix in ("", "-wal", "-shm"):
                secure_private_file(
                    Path(f"{self.path}{suffix}"),
                    category="telegram-reviews",
                )
