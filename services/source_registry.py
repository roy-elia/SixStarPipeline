"""Protected source-account registry with bounded health quarantine."""

from __future__ import annotations

import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator, Sequence

from config import Settings, get_settings
from models import Platform
from services.checkpoint_security import (
    dedicated_storage_path,
    ensure_dedicated_storage_directory,
    migrate_legacy_sqlite,
    secure_private_file,
)


_HANDLE_PATTERN = re.compile(r"^[A-Za-z0-9._-]{2,64}$")
_HEALTH_STATES = ("unknown", "healthy", "unavailable", "irrelevant")
_PROSPECT_STATES = ("relevant", "irrelevant", "unavailable")
_FAILURE_REASON_CODES = frozenset(
    {
        "probe_timeout",
        "profile_empty",
        "profile_restricted",
        "provider_blocked",
        "provider_unavailable",
    }
)
#: Failures that describe TikTok or this host rather than the profile. They get
#: the short flat backoff and never count toward the handle-drift alert alone.
HOST_FAILURE_REASON_CODES = frozenset(
    {"probe_timeout", "provider_blocked", "provider_unavailable"}
)
_PROSPECT_REASON_CODES = _FAILURE_REASON_CODES | {"no_tennis_candidates"}
SCHEMA_VERSION = 1


@dataclass(frozen=True, slots=True)
class SourceHealth:
    account: str
    source_platform: Platform
    destination_platform: Platform
    health_state: str
    enabled: bool
    consecutive_failures: int
    candidate_count: int
    tennis_candidate_count: int
    max_view_count: int
    last_checked_at: datetime | None
    retry_after: datetime | None
    last_error_type: str | None

    @property
    def reason_code(self) -> str | None:
        """Return a bounded operational reason without provider diagnostics."""

        if self.health_state == "irrelevant":
            return "no_tennis_candidates"
        if self.health_state != "unavailable":
            return None
        if self.last_error_type in _FAILURE_REASON_CODES:
            return self.last_error_type
        return "provider_unavailable"


@dataclass(frozen=True, slots=True)
class SourceProspect:
    """Public profile metrics kept outside the rights-approved source pool."""

    account: str
    source_platform: Platform
    destination_platform: Platform
    prospect_state: str
    candidate_count: int
    tennis_candidate_count: int
    max_view_count: int
    reason_code: str | None
    discovery_basis: str
    consecutive_irrelevant: int
    last_checked_at: datetime


class SourceRegistry:
    """Keep runtime source selection separate from rights authorization."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        runs_dir: Path | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        raw_path = (
            runs_dir / "source_registry.sqlite"
            if runs_dir is not None
            else self.settings.source_registry_path
        ).expanduser()
        self.requested_path = raw_path
        self.path = dedicated_storage_path(raw_path, "ledgers")
        self._prepare_database()

    def register_many(
        self,
        accounts: Sequence[str],
        *,
        source_platform: Platform,
        destination_platform: Platform,
        now: datetime | None = None,
    ) -> None:
        timestamp = self._utc(now).isoformat()
        normalized = tuple(dict.fromkeys(self.normalize_account(item) for item in accounts))
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.executemany(
                """
                INSERT INTO source_health (
                    account, source_platform, destination_platform, health_state,
                    enabled, consecutive_failures, candidate_count,
                    tennis_candidate_count, max_view_count, last_checked_at,
                    retry_after, last_error_type, registered_at, updated_at
                ) VALUES (?, ?, ?, 'unknown', 1, 0, 0, 0, 0, NULL, NULL, NULL, ?, ?)
                ON CONFLICT(account, source_platform, destination_platform)
                DO UPDATE SET updated_at = excluded.updated_at
                """,
                (
                    (
                        account,
                        source_platform.value,
                        destination_platform.value,
                        timestamp,
                        timestamp,
                    )
                    for account in normalized
                ),
            )
            connection.commit()

    def due_accounts(
        self,
        *,
        source_platform: Platform,
        destination_platform: Platform,
        now: datetime | None = None,
        probe_interval_seconds: int,
        limit: int = 25,
    ) -> list[str]:
        instant = self._utc(now)
        stale_before = instant - timedelta(seconds=probe_interval_seconds)
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT account
                FROM source_health
                WHERE source_platform = ? AND destination_platform = ?
                  AND enabled = 1
                  AND (
                    last_checked_at IS NULL
                    OR (
                        health_state IN ('unknown', 'healthy')
                        AND last_checked_at <= ?
                    )
                    OR (
                        health_state IN ('unavailable', 'irrelevant')
                        AND (retry_after IS NULL OR retry_after <= ?)
                    )
                  )
                ORDER BY
                    CASE health_state
                        WHEN 'unknown' THEN 0
                        WHEN 'healthy' THEN 1
                        ELSE 2
                    END,
                    COALESCE(last_checked_at, registered_at),
                    account
                LIMIT ?
                """,
                (
                    source_platform.value,
                    destination_platform.value,
                    stale_before.isoformat(),
                    instant.isoformat(),
                    limit,
                ),
            ).fetchall()
        return [str(row["account"]) for row in rows]

    def active_accounts(
        self,
        *,
        source_platform: Platform,
        destination_platform: Platform,
        now: datetime | None = None,
        limit: int = 25,
    ) -> list[str]:
        """Return healthy/unknown sources ordered by observed supply strength."""

        instant = self._utc(now)
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT account
                FROM source_health
                WHERE source_platform = ? AND destination_platform = ?
                  AND enabled = 1
                  AND (
                    health_state IN ('unknown', 'healthy')
                    OR (
                        health_state IN ('unavailable', 'irrelevant')
                        AND retry_after IS NOT NULL AND retry_after <= ?
                    )
                  )
                ORDER BY
                    CASE health_state
                        WHEN 'healthy' THEN 0
                        WHEN 'unknown' THEN 1
                        ELSE 2
                    END,
                    tennis_candidate_count DESC,
                    max_view_count DESC,
                    account
                LIMIT ?
                """,
                (
                    source_platform.value,
                    destination_platform.value,
                    instant.isoformat(),
                    limit,
                ),
            ).fetchall()
        return [str(row["account"]) for row in rows]

    def starvation_probe_accounts(
        self,
        *,
        source_platform: Platform,
        destination_platform: Platform,
        now: datetime | None = None,
        minimum_interval_seconds: int,
        limit: int = 1,
    ) -> list[str]:
        """Select a bounded cooled-down profile when the candidate queue is empty."""

        if minimum_interval_seconds < 1:
            raise ValueError("starvation probe interval must be positive")
        if not 1 <= limit <= 5:
            raise ValueError("starvation probe limit must be between one and five")
        cutoff = self._utc(now) - timedelta(seconds=minimum_interval_seconds)
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT account
                FROM source_health
                WHERE source_platform = ? AND destination_platform = ?
                  AND enabled = 1
                  AND health_state IN ('unavailable', 'irrelevant')
                  AND last_checked_at IS NOT NULL
                  AND last_checked_at <= ?
                ORDER BY last_checked_at, consecutive_failures, account
                LIMIT ?
                """,
                (
                    source_platform.value,
                    destination_platform.value,
                    cutoff.isoformat(),
                    limit,
                ),
            ).fetchall()
        return [str(row["account"]) for row in rows]

    def record_success(
        self,
        account: str,
        *,
        source_platform: Platform,
        destination_platform: Platform,
        candidate_count: int,
        tennis_candidate_count: int,
        max_view_count: int,
        now: datetime | None = None,
    ) -> None:
        if min(candidate_count, tennis_candidate_count, max_view_count) < 0:
            raise ValueError("source health counters cannot be negative")
        if tennis_candidate_count > candidate_count:
            raise ValueError("tennis candidate count cannot exceed candidate count")
        instant = self._utc(now)
        relevant = tennis_candidate_count > 0
        retry_after = (
            None
            if relevant
            else instant + timedelta(
                seconds=self.settings.source_registry_irrelevant_retry_seconds
            )
        )
        self._update_probe(
            account,
            source_platform=source_platform,
            destination_platform=destination_platform,
            health_state="healthy" if relevant else "irrelevant",
            consecutive_failures=0,
            candidate_count=candidate_count,
            tennis_candidate_count=tennis_candidate_count,
            max_view_count=max_view_count,
            retry_after=retry_after,
            last_error_type=None,
            now=instant,
        )

    def record_failure(
        self,
        account: str,
        *,
        source_platform: Platform,
        destination_platform: Platform,
        error_type: str,
        now: datetime | None = None,
    ) -> None:
        instant = self._utc(now)
        normalized_error = error_type.strip()[:128]
        if not normalized_error:
            raise ValueError("source health failure requires an error type")
        health = self.get(
            account,
            source_platform=source_platform,
            destination_platform=destination_platform,
        )
        host_side = normalized_error in HOST_FAILURE_REASON_CODES
        previous = health.last_error_type if health is not None else None
        if previous is not None and (previous in HOST_FAILURE_REASON_CODES) != host_side:
            # Count consecutive failures of one kind only. Otherwise a run of
            # host blocks pushes a later private-profile failure past the
            # handle-drift threshold without ever alerting, and a block that
            # follows two profile failures looks like a third.
            failures = 1
        else:
            failures = (health.consecutive_failures if health is not None else 0) + 1
        if host_side:
            # A host-level block or provider fault says nothing about the
            # profile; doubling it would bench a healthy source for days after
            # the block lifts.
            backoff = self.settings.source_registry_blocked_retry_seconds
        else:
            backoff = min(
                self.settings.source_registry_unavailable_retry_seconds
                * (2 ** min(failures - 1, 4)),
                7 * 24 * 60 * 60,
            )
        self._update_probe(
            account,
            source_platform=source_platform,
            destination_platform=destination_platform,
            health_state="unavailable",
            consecutive_failures=failures,
            candidate_count=0,
            tennis_candidate_count=0,
            max_view_count=0,
            retry_after=instant + timedelta(seconds=backoff),
            last_error_type=normalized_error,
            now=instant,
        )

    def list_health(
        self,
        *,
        source_platform: Platform | None = None,
        destination_platform: Platform | None = None,
    ) -> list[SourceHealth]:
        clauses: list[str] = []
        values: list[str] = []
        if source_platform is not None:
            clauses.append("source_platform = ?")
            values.append(source_platform.value)
        if destination_platform is not None:
            clauses.append("destination_platform = ?")
            values.append(destination_platform.value)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connection() as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM source_health
                {where}
                ORDER BY source_platform, destination_platform, account
                """,
                values,
            ).fetchall()
        return [self._health(row) for row in rows]

    def set_enabled(
        self,
        account: str,
        *,
        source_platform: Platform,
        destination_platform: Platform,
        enabled: bool,
        now: datetime | None = None,
    ) -> None:
        normalized = self.normalize_account(account)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                UPDATE source_health
                SET enabled = ?, updated_at = ?
                WHERE account = ? AND source_platform = ?
                  AND destination_platform = ?
                """,
                (
                    int(enabled),
                    self._utc(now).isoformat(),
                    normalized,
                    source_platform.value,
                    destination_platform.value,
                ),
            )
            if cursor.rowcount != 1:
                connection.rollback()
                raise ValueError("source account is not registered for this route")
            connection.commit()

    def record_prospect(
        self,
        account: str,
        *,
        source_platform: Platform,
        destination_platform: Platform,
        prospect_state: str,
        candidate_count: int,
        tennis_candidate_count: int,
        max_view_count: int,
        reason_code: str | None,
        discovery_basis: str,
        now: datetime | None = None,
    ) -> None:
        """Store bounded public metrics without granting publication access."""

        if prospect_state not in _PROSPECT_STATES:
            raise ValueError("source prospect state is invalid")
        if min(candidate_count, tennis_candidate_count, max_view_count) < 0:
            raise ValueError("source prospect counters cannot be negative")
        if tennis_candidate_count > candidate_count:
            raise ValueError("tennis candidate count cannot exceed candidate count")
        normalized_basis = discovery_basis.strip()[:64]
        if not normalized_basis:
            raise ValueError("source prospect requires a discovery basis")
        normalized_reason = reason_code.strip()[:64] if reason_code else None
        if (
            normalized_reason is not None
            and normalized_reason not in _PROSPECT_REASON_CODES
        ):
            raise ValueError("source prospect reason code is invalid")
        if prospect_state == "relevant" and normalized_reason is not None:
            raise ValueError("relevant source prospect cannot have a failure reason")
        if (
            prospect_state == "irrelevant"
            and normalized_reason != "no_tennis_candidates"
        ):
            raise ValueError(
                "irrelevant source prospect requires no_tennis_candidates"
            )
        if (
            prospect_state == "unavailable"
            and normalized_reason not in _FAILURE_REASON_CODES
        ):
            raise ValueError("unavailable source prospect requires a failure reason")
        timestamp = self._utc(now).isoformat()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT consecutive_irrelevant FROM source_prospects
                WHERE account = ? AND source_platform = ?
                  AND destination_platform = ?
                """,
                (
                    self.normalize_account(account),
                    source_platform.value,
                    destination_platform.value,
                ),
            ).fetchone()
            previous_irrelevant = (
                int(row["consecutive_irrelevant"]) if row is not None else 0
            )
            consecutive_irrelevant = (
                previous_irrelevant + 1 if prospect_state == "irrelevant" else 0
            )
            connection.execute(
                """
                INSERT INTO source_prospects (
                    account, source_platform, destination_platform,
                    prospect_state, candidate_count, tennis_candidate_count,
                    max_view_count, reason_code, discovery_basis,
                    consecutive_irrelevant, last_checked_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account, source_platform, destination_platform)
                DO UPDATE SET
                    prospect_state = excluded.prospect_state,
                    candidate_count = excluded.candidate_count,
                    tennis_candidate_count = excluded.tennis_candidate_count,
                    max_view_count = excluded.max_view_count,
                    reason_code = excluded.reason_code,
                    discovery_basis = excluded.discovery_basis,
                    consecutive_irrelevant = excluded.consecutive_irrelevant,
                    last_checked_at = excluded.last_checked_at
                """,
                (
                    self.normalize_account(account),
                    source_platform.value,
                    destination_platform.value,
                    prospect_state,
                    candidate_count,
                    tennis_candidate_count,
                    max_view_count,
                    normalized_reason,
                    normalized_basis,
                    consecutive_irrelevant,
                    timestamp,
                ),
            )
            connection.commit()

    def list_prospects(
        self,
        *,
        source_platform: Platform | None = None,
        destination_platform: Platform | None = None,
    ) -> list[SourceProspect]:
        """Return prospects without mixing them into active source selection."""

        clauses: list[str] = []
        values: list[str] = []
        if source_platform is not None:
            clauses.append("source_platform = ?")
            values.append(source_platform.value)
        if destination_platform is not None:
            clauses.append("destination_platform = ?")
            values.append(destination_platform.value)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connection() as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM source_prospects
                {where}
                ORDER BY tennis_candidate_count DESC, max_view_count DESC, account
                """,
                values,
            ).fetchall()
        return [self._prospect(row) for row in rows]

    def get(
        self,
        account: str,
        *,
        source_platform: Platform,
        destination_platform: Platform,
    ) -> SourceHealth | None:
        normalized = self.normalize_account(account)
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT * FROM source_health
                WHERE account = ? AND source_platform = ?
                  AND destination_platform = ?
                """,
                (
                    normalized,
                    source_platform.value,
                    destination_platform.value,
                ),
            ).fetchone()
        return self._health(row) if row is not None else None

    def _update_probe(
        self,
        account: str,
        *,
        source_platform: Platform,
        destination_platform: Platform,
        health_state: str,
        consecutive_failures: int,
        candidate_count: int,
        tennis_candidate_count: int,
        max_view_count: int,
        retry_after: datetime | None,
        last_error_type: str | None,
        now: datetime,
    ) -> None:
        if health_state not in _HEALTH_STATES:
            raise ValueError("source health state is invalid")
        normalized = self.normalize_account(account)
        timestamp = now.isoformat()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                UPDATE source_health
                SET health_state = ?, consecutive_failures = ?,
                    candidate_count = ?, tennis_candidate_count = ?,
                    max_view_count = ?, last_checked_at = ?, retry_after = ?,
                    last_error_type = ?, updated_at = ?
                WHERE account = ? AND source_platform = ?
                  AND destination_platform = ? AND enabled = 1
                """,
                (
                    health_state,
                    consecutive_failures,
                    candidate_count,
                    tennis_candidate_count,
                    max_view_count,
                    timestamp,
                    retry_after.isoformat() if retry_after is not None else None,
                    last_error_type,
                    timestamp,
                    normalized,
                    source_platform.value,
                    destination_platform.value,
                ),
            )
            if cursor.rowcount != 1:
                connection.rollback()
                raise RuntimeError("source must be registered before health update")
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
                CREATE TABLE IF NOT EXISTS source_health (
                    account TEXT NOT NULL,
                    source_platform TEXT NOT NULL,
                    destination_platform TEXT NOT NULL,
                    health_state TEXT NOT NULL CHECK (
                        health_state IN (
                            'unknown', 'healthy', 'unavailable', 'irrelevant'
                        )
                    ),
                    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
                    consecutive_failures INTEGER NOT NULL DEFAULT 0,
                    candidate_count INTEGER NOT NULL DEFAULT 0,
                    tennis_candidate_count INTEGER NOT NULL DEFAULT 0,
                    max_view_count INTEGER NOT NULL DEFAULT 0,
                    last_checked_at TEXT,
                    retry_after TEXT,
                    last_error_type TEXT,
                    registered_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (
                        account, source_platform, destination_platform
                    )
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS source_health_selection_idx
                ON source_health(
                    source_platform, destination_platform, enabled,
                    health_state, retry_after
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS source_prospects (
                    account TEXT NOT NULL,
                    source_platform TEXT NOT NULL,
                    destination_platform TEXT NOT NULL,
                    prospect_state TEXT NOT NULL CHECK (
                        prospect_state IN ('relevant', 'irrelevant', 'unavailable')
                    ),
                    candidate_count INTEGER NOT NULL DEFAULT 0,
                    tennis_candidate_count INTEGER NOT NULL DEFAULT 0,
                    max_view_count INTEGER NOT NULL DEFAULT 0,
                    reason_code TEXT,
                    discovery_basis TEXT NOT NULL,
                    consecutive_irrelevant INTEGER NOT NULL DEFAULT 0,
                    last_checked_at TEXT NOT NULL,
                    PRIMARY KEY (
                        account, source_platform, destination_platform
                    )
                )
                """
            )
            columns = {
                str(row["name"])
                for row in connection.execute(
                    "PRAGMA table_info(source_prospects)"
                ).fetchall()
            }
            if "consecutive_irrelevant" not in columns:
                connection.execute(
                    """
                    ALTER TABLE source_prospects
                    ADD COLUMN consecutive_irrelevant INTEGER NOT NULL DEFAULT 0
                    """
                )
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            connection.commit()

    @staticmethod
    def _schema_version(connection: sqlite3.Connection) -> int:
        """Read the migration marker that keeps dashboard reads off the write path."""

        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if version not in (0, SCHEMA_VERSION):
            raise RuntimeError(f"unsupported source registry schema: {version}")
        return version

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
    def normalize_account(value: str) -> str:
        normalized = value.strip().lstrip("@").casefold()
        if not _HANDLE_PATTERN.fullmatch(normalized):
            raise ValueError("source account must be a plain platform handle")
        return normalized

    @staticmethod
    def _health(row: sqlite3.Row) -> SourceHealth:
        return SourceHealth(
            account=str(row["account"]),
            source_platform=Platform(str(row["source_platform"])),
            destination_platform=Platform(str(row["destination_platform"])),
            health_state=str(row["health_state"]),
            enabled=bool(row["enabled"]),
            consecutive_failures=int(row["consecutive_failures"]),
            candidate_count=int(row["candidate_count"]),
            tennis_candidate_count=int(row["tennis_candidate_count"]),
            max_view_count=int(row["max_view_count"]),
            last_checked_at=SourceRegistry._optional_datetime(
                row["last_checked_at"]
            ),
            retry_after=SourceRegistry._optional_datetime(row["retry_after"]),
            last_error_type=(
                str(row["last_error_type"])
                if row["last_error_type"] is not None
                else None
            ),
        )

    @staticmethod
    def _prospect(row: sqlite3.Row) -> SourceProspect:
        return SourceProspect(
            account=str(row["account"]),
            source_platform=Platform(str(row["source_platform"])),
            destination_platform=Platform(str(row["destination_platform"])),
            prospect_state=str(row["prospect_state"]),
            candidate_count=int(row["candidate_count"]),
            tennis_candidate_count=int(row["tennis_candidate_count"]),
            max_view_count=int(row["max_view_count"]),
            reason_code=(
                str(row["reason_code"])
                if row["reason_code"] is not None
                else None
            ),
            discovery_basis=str(row["discovery_basis"]),
            consecutive_irrelevant=int(row["consecutive_irrelevant"]),
            last_checked_at=datetime.fromisoformat(str(row["last_checked_at"])),
        )

    @staticmethod
    def _optional_datetime(value: object) -> datetime | None:
        return datetime.fromisoformat(str(value)) if value is not None else None

    @staticmethod
    def _utc(value: datetime | None) -> datetime:
        instant = value or datetime.now(timezone.utc)
        if instant.tzinfo is None:
            raise ValueError("source registry timestamps must be timezone-aware")
        return instant.astimezone(timezone.utc)
