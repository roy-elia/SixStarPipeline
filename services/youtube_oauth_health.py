"""Secret-free cached health state for unattended YouTube OAuth."""

from __future__ import annotations

import hashlib
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

from config import Settings, get_settings
from services.checkpoint_security import (
    dedicated_storage_path,
    ensure_dedicated_storage_directory,
    migrate_legacy_sqlite,
    secure_private_file,
)
from services.oauth_tokens import OAuthTokenError, OAuthTokenStore, YouTubeTokenRecord

#: How often an unresolved OAuth failure re-alerts. A revoked credential only
#: clears when the operator re-authorises, so a single alert is not enough:
#: one was missed and the route sat idle for five days.
UNHEALTHY_REALERT_INTERVAL = timedelta(hours=24)


@dataclass(frozen=True, slots=True)
class YouTubeOAuthHealth:
    ready: bool
    reason_code: str
    checked_at: datetime
    valid_until: datetime
    expected_channel_id: str
    observed_channel_id: str | None
    token_revision: str


class YouTubeOAuthHealthStore:
    """Persist only bounded diagnostics, never credentials or provider bodies."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        runs_dir: Path | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        raw_path = (
            runs_dir / "youtube_oauth_health.sqlite"
            if runs_dir is not None
            else self.settings.youtube_oauth_health_path
        ).expanduser()
        self.requested_path = raw_path
        self.path = dedicated_storage_path(raw_path, "ledgers")
        self._prepare_database()

    def current(
        self,
        *,
        now: datetime | None = None,
        token_revision: str | None = None,
    ) -> YouTubeOAuthHealth | None:
        instant = self._utc(now)
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM youtube_oauth_health WHERE singleton_id = 1"
            ).fetchone()
        if row is None:
            return None
        health = self._health(row)
        if health.valid_until <= instant:
            return None
        if token_revision is not None and health.token_revision != token_revision:
            return None
        return health

    def save(
        self,
        *,
        ready: bool,
        reason_code: str,
        expected_channel_id: str,
        observed_channel_id: str | None,
        token_revision: str,
        now: datetime | None = None,
        ttl_seconds: float | None = None,
    ) -> YouTubeOAuthHealth:
        instant = self._utc(now)
        reason = reason_code.strip()[:80]
        if not reason or not expected_channel_id or not token_revision:
            raise ValueError("YouTube OAuth health fields cannot be blank")
        ttl = ttl_seconds
        if ttl is None:
            ttl = (
                self.settings.youtube_oauth_health_success_ttl_seconds
                if ready
                else self.settings.youtube_oauth_health_failure_ttl_seconds
            )
        if ttl <= 0:
            raise ValueError("YouTube OAuth health TTL must be positive")
        valid_until = instant + timedelta(seconds=ttl)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO youtube_oauth_health (
                    singleton_id, ready, reason_code, checked_at, valid_until,
                    expected_channel_id, observed_channel_id, token_revision,
                    notified_ready
                ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, NULL)
                ON CONFLICT(singleton_id) DO UPDATE SET
                    ready = excluded.ready,
                    reason_code = excluded.reason_code,
                    checked_at = excluded.checked_at,
                    valid_until = excluded.valid_until,
                    expected_channel_id = excluded.expected_channel_id,
                    observed_channel_id = excluded.observed_channel_id,
                    token_revision = excluded.token_revision,
                    notified_ready = CASE
                        WHEN youtube_oauth_health.ready = excluded.ready
                          AND youtube_oauth_health.reason_code = excluded.reason_code
                        THEN youtube_oauth_health.notified_ready
                        ELSE NULL
                    END
                """,
                (
                    int(ready),
                    reason,
                    instant.isoformat(),
                    valid_until.isoformat(),
                    expected_channel_id,
                    observed_channel_id,
                    token_revision,
                ),
            )
            connection.commit()
        return YouTubeOAuthHealth(
            ready=ready,
            reason_code=reason,
            checked_at=instant,
            valid_until=valid_until,
            expected_channel_id=expected_channel_id,
            observed_channel_id=observed_channel_id,
            token_revision=token_revision,
        )

    def consume_notification_transition(
        self,
        health: YouTubeOAuthHealth,
        *,
        repeat_after: timedelta = UNHEALTHY_REALERT_INTERVAL,
    ) -> bool:
        """Return true once per ready/reason transition, and again while broken.

        De-duplicating purely on the transition means a credential that stays
        rejected alerts exactly once and then goes quiet. That happened: a
        refresh token was revoked, the single alert was missed, and the route
        published nothing for five days while every later check reported the
        same reason and stayed silent.

        A healthy state still notifies once. An unhealthy one re-notifies every
        ``repeat_after``, because the operator has to act and the condition does
        not clear itself.
        """

        marker = f"{int(health.ready)}:{health.reason_code}"
        if not health.ready:
            window = max(1.0, repeat_after.total_seconds())
            marker = f"{marker}@{int(health.checked_at.timestamp() // window)}"
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT notified_ready FROM youtube_oauth_health
                WHERE singleton_id = 1
                """
            ).fetchone()
            if row is None or row["notified_ready"] == marker:
                connection.commit()
                return False
            connection.execute(
                """
                UPDATE youtube_oauth_health
                SET notified_ready = ?
                WHERE singleton_id = 1
                """,
                (marker,),
            )
            connection.commit()
        return True

    @staticmethod
    def token_revision(settings: Settings) -> str:
        """Bind health to an authorization grant, not routine token refreshes."""

        store = OAuthTokenStore(settings.oauth_token_store_path)
        try:
            record = store.load("youtube")
        except OAuthTokenError:
            record = None
        if isinstance(record, YouTubeTokenRecord) and record.authorization_revision:
            payload = f"youtube-authorization:{record.authorization_revision}"
            return hashlib.sha256(payload.encode("utf-8")).hexdigest()
        # Legacy records receive a durable revision on their next refresh.
        try:
            stat_result = store.path.stat()
        except FileNotFoundError:
            return "missing"
        payload = (
            f"{store.path.resolve()}\n{stat_result.st_ino}\n"
            f"{stat_result.st_size}\n{stat_result.st_mtime_ns}"
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _prepare_database(self) -> None:
        ensure_dedicated_storage_directory(self.requested_path.parent, "ledgers")
        migrate_legacy_sqlite(self.requested_path, self.path, category="ledgers")
        secure_private_file(self.path, category="ledgers")
        with self._connection() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS youtube_oauth_health (
                    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
                    ready INTEGER NOT NULL CHECK (ready IN (0, 1)),
                    reason_code TEXT NOT NULL,
                    checked_at TEXT NOT NULL,
                    valid_until TEXT NOT NULL,
                    expected_channel_id TEXT NOT NULL,
                    observed_channel_id TEXT,
                    token_revision TEXT NOT NULL,
                    notified_ready TEXT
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
    def _health(row: sqlite3.Row) -> YouTubeOAuthHealth:
        return YouTubeOAuthHealth(
            ready=bool(row["ready"]),
            reason_code=str(row["reason_code"]),
            checked_at=datetime.fromisoformat(str(row["checked_at"])),
            valid_until=datetime.fromisoformat(str(row["valid_until"])),
            expected_channel_id=str(row["expected_channel_id"]),
            observed_channel_id=(
                str(row["observed_channel_id"])
                if row["observed_channel_id"] is not None
                else None
            ),
            token_revision=str(row["token_revision"]),
        )

    @staticmethod
    def _utc(value: datetime | None) -> datetime:
        instant = value or datetime.now(timezone.utc)
        if instant.tzinfo is None:
            raise ValueError("OAuth health timestamps must be timezone-aware")
        return instant.astimezone(timezone.utc)
