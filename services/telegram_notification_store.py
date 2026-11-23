"""Persistent grouping state for Telegram operational notifications."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Iterator

from config import Settings, get_settings
from services.checkpoint_security import (
    dedicated_storage_path,
    ensure_dedicated_storage_directory,
    migrate_legacy_sqlite,
    secure_private_file,
)


_PENDING_RETRY_AFTER = timedelta(seconds=60)


class NotificationAction(str, Enum):
    """What the Telegram sender should do with one notification occurrence."""

    SEND = "send"
    EDIT = "edit"
    SUPPRESS = "suppress"


@dataclass(frozen=True, slots=True)
class NotificationClaim:
    """Atomic grouping decision returned before a Telegram request is made."""

    fingerprint: str
    generation: str
    action: NotificationAction
    occurrences: int
    message_id: int | None


class TelegramNotificationStore:
    """Group identical alerts across the scheduler's short-lived processes."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.requested_path = self.settings.telegram_notification_state_path.expanduser()
        self.path = dedicated_storage_path(self.requested_path, "ledgers")
        self._prepare_database()

    def claim(
        self,
        fingerprint: str,
        *,
        now: datetime,
        window: timedelta,
    ) -> NotificationClaim:
        """Reserve a new alert or fold it into the current message window."""

        if len(fingerprint) != 64:
            raise ValueError("notification fingerprint must be a SHA-256 digest")
        if window.total_seconds() <= 0:
            raise ValueError("notification grouping window must be positive")
        instant = self._utc(now)
        generation = instant.isoformat()
        cutoff = (instant - window).isoformat()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM telegram_notification_windows WHERE fingerprint = ?",
                (fingerprint,),
            ).fetchone()
            if row is not None and row["first_seen_at"] >= cutoff:
                message_id = row["message_id"]
                if message_id is None:
                    pending_since = datetime.fromisoformat(str(row["last_seen_at"]))
                    if pending_since >= instant - _PENDING_RETRY_AFTER:
                        connection.commit()
                        return NotificationClaim(
                            fingerprint=fingerprint,
                            generation=str(row["generation"]),
                            action=NotificationAction.SUPPRESS,
                            occurrences=int(row["occurrences"]),
                            message_id=None,
                        )
                else:
                    occurrences = int(row["occurrences"]) + 1
                    connection.execute(
                        """
                        UPDATE telegram_notification_windows
                        SET occurrences = ?, last_seen_at = ?
                        WHERE fingerprint = ?
                        """,
                        (occurrences, instant.isoformat(), fingerprint),
                    )
                    connection.commit()
                    return NotificationClaim(
                        fingerprint=fingerprint,
                        generation=str(row["generation"]),
                        action=NotificationAction.EDIT,
                        occurrences=occurrences,
                        message_id=int(message_id),
                    )

            connection.execute(
                """
                INSERT INTO telegram_notification_windows (
                    fingerprint, generation, message_id, occurrences,
                    first_seen_at, last_seen_at
                ) VALUES (?, ?, NULL, 1, ?, ?)
                ON CONFLICT(fingerprint) DO UPDATE SET
                    generation = excluded.generation,
                    message_id = NULL,
                    occurrences = 1,
                    first_seen_at = excluded.first_seen_at,
                    last_seen_at = excluded.last_seen_at
                """,
                (fingerprint, generation, instant.isoformat(), instant.isoformat()),
            )
            connection.execute(
                "DELETE FROM telegram_notification_windows WHERE last_seen_at < ?",
                ((instant - timedelta(days=7)).isoformat(),),
            )
            connection.commit()
        return NotificationClaim(
            fingerprint=fingerprint,
            generation=generation,
            action=NotificationAction.SEND,
            occurrences=1,
            message_id=None,
        )

    def record_message(self, claim: NotificationClaim, message_id: int) -> None:
        """Attach Telegram's message id to the generation that was sent."""

        if message_id <= 0:
            raise ValueError("Telegram message id must be positive")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE telegram_notification_windows
                SET message_id = ?
                WHERE fingerprint = ? AND generation = ?
                """,
                (message_id, claim.fingerprint, claim.generation),
            )
            connection.commit()

    def abandon(self, claim: NotificationClaim) -> None:
        """Release an unsent generation so a later occurrence can try again."""

        if claim.action is not NotificationAction.SEND:
            return
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                DELETE FROM telegram_notification_windows
                WHERE fingerprint = ? AND generation = ? AND message_id IS NULL
                """,
                (claim.fingerprint, claim.generation),
            )
            connection.commit()

    def _prepare_database(self) -> None:
        ensure_dedicated_storage_directory(self.requested_path.parent, "ledgers")
        migrate_legacy_sqlite(
            self.requested_path,
            self.path,
            category="ledgers",
        )
        secure_private_file(self.path, category="ledgers")
        with self._connection() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS telegram_notification_windows (
                    fingerprint TEXT PRIMARY KEY CHECK(length(fingerprint) = 64),
                    generation TEXT NOT NULL,
                    message_id INTEGER,
                    occurrences INTEGER NOT NULL CHECK(occurrences > 0),
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL
                )
                """
            )

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        self._tighten_permissions()
        connection = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 30000")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = FULL")
        try:
            yield connection
        finally:
            connection.close()
            self._tighten_permissions()

    def _tighten_permissions(self) -> None:
        secure_private_file(self.path, category="ledgers")
        for suffix in ("-wal", "-shm"):
            secure_private_file(Path(f"{self.path}{suffix}"), category="ledgers")

    @staticmethod
    def _utc(value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("notification clock must be timezone-aware")
        return value.astimezone(timezone.utc)
