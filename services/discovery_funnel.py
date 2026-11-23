"""Accumulate why discovery runs find nothing, so the binding gate is visible.

The per-run diagnostic answers "why did *this* run find nothing". It is written
to a single file that every subsequent run overwrites, and the supervisors cycle
roughly a hundred times a day, so it can only ever show the most recent answer.
That is enough to explain one empty run and useless for the question that
actually matters: across a day of cycling, which gate is rejecting everything?

This ledger keeps one row per (run, reason code) with the day it happened, which
turns that into a counting question. It stores classified codes and route names
only - never source identifiers, URLs, titles or log text - so it carries
nothing that would be sensitive to keep.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from config import Settings, get_settings
from services.checkpoint_security import (
    dedicated_storage_path,
    ensure_dedicated_storage_directory,
    migrate_legacy_sqlite,
    secure_private_file,
)

#: Rows older than this are pruned on write. Long enough to see a week-over-week
#: shift, short enough that the file stays trivially small.
RETENTION_DAYS = 30
#: Bound on what one run may contribute, so a pathological log cannot flood the
#: table and skew the rollup.
MAX_REASONS_PER_RUN = 12


@dataclass(frozen=True, slots=True)
class FunnelReason:
    """How often one reason code fired, what it cost, and when it last did."""

    reason_code: str
    runs: int
    last_seen: datetime
    #: Candidates this gate removed across the window. Gates legitimately fire
    #: together, so the number of runs mentioning a code cannot rank them
    #: against each other; this can.
    candidates: int = 0


@dataclass(frozen=True, slots=True)
class FunnelSummary:
    """A window of discovery outcomes, and what stopped them."""

    since: datetime
    total_runs: int
    barren_runs: int
    reasons: tuple[FunnelReason, ...]

    @property
    def barren_share(self) -> float:
        """Fraction of runs in the window that produced no candidate."""

        return self.barren_runs / self.total_runs if self.total_runs else 0.0

    @property
    def binding_reason(self) -> str | None:
        """The gate that removed the most candidates, which is where to look."""

        return self.reasons[0].reason_code if self.reasons else None


class DiscoveryFunnelLedger:
    """Count discovery outcomes per reason so the funnel can be read over time."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        runs_dir: Path | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        raw_path = (
            runs_dir / "discovery_funnel.sqlite"
            if runs_dir is not None
            else self.settings.discovery_funnel_path
        ).expanduser()
        self.requested_path = raw_path
        self.path = dedicated_storage_path(raw_path, "ledgers")
        self._prepare_database()

    def record(
        self,
        *,
        route: str,
        exit_code: int,
        found_candidate: bool,
        reason_codes: Sequence[str] | Sequence[tuple[str, int]] = (),
        now: datetime | None = None,
    ) -> None:
        """Record one discovery run and every gate that rejected within it.

        A run that found a candidate is recorded too. Without that denominator
        a reason count cannot distinguish "this gate rejects everything" from
        "discovery simply ran more often today".

        Codes may carry how many candidates they removed. Bare codes are
        recorded as one, so a caller that does not count still reads correctly.
        """

        instant = self._utc(now)
        cleaned = self._clean_codes(reason_codes)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                INSERT INTO discovery_runs (observed_at, route, exit_code, found_candidate)
                VALUES (?, ?, ?, ?)
                """,
                (instant.isoformat(), route[:64], int(exit_code), int(found_candidate)),
            )
            run_id = cursor.lastrowid
            connection.executemany(
                """
                INSERT INTO discovery_run_reasons (
                    run_id, observed_at, reason_code, candidate_count
                )
                VALUES (?, ?, ?, ?)
                """,
                [
                    (run_id, instant.isoformat(), code, count)
                    for code, count in cleaned
                ],
            )
            cutoff = (instant - timedelta(days=RETENTION_DAYS)).isoformat()
            connection.execute(
                "DELETE FROM discovery_run_reasons WHERE observed_at < ?", (cutoff,)
            )
            connection.execute(
                "DELETE FROM discovery_runs WHERE observed_at < ?", (cutoff,)
            )
            connection.execute("COMMIT")

    def summary(
        self,
        *,
        days: int = 1,
        route: str | None = None,
        now: datetime | None = None,
    ) -> FunnelSummary:
        """Roll the window up into per-reason run counts, worst gate first."""

        instant = self._utc(now)
        since = instant - timedelta(days=max(1, days))
        route_clause = " AND route = ?" if route else ""
        params: list[object] = [since.isoformat()]
        if route:
            params.append(route)
        with self._connection() as connection:
            totals = connection.execute(
                "SELECT COUNT(*) total, "
                "COALESCE(SUM(1 - found_candidate), 0) barren "
                f"FROM discovery_runs WHERE observed_at >= ?{route_clause}",
                params,
            ).fetchone()
            rows = connection.execute(
                "SELECT r.reason_code code, COUNT(DISTINCT r.run_id) runs, "
                "COALESCE(SUM(r.candidate_count), 0) candidates, "
                "MAX(r.observed_at) last_seen "
                "FROM discovery_run_reasons r "
                "JOIN discovery_runs d ON d.id = r.run_id "
                f"WHERE r.observed_at >= ?{route_clause} "
                "GROUP BY r.reason_code "
                "ORDER BY candidates DESC, runs DESC, code ASC",
                params,
            ).fetchall()
        return FunnelSummary(
            since=since,
            total_runs=int(totals["total"] or 0),
            barren_runs=int(totals["barren"] or 0),
            reasons=tuple(
                FunnelReason(
                    reason_code=str(row["code"]),
                    runs=int(row["runs"]),
                    last_seen=datetime.fromisoformat(str(row["last_seen"])),
                    candidates=int(row["candidates"] or 0),
                )
                for row in rows
            ),
        )

    @staticmethod
    def _clean_codes(
        reason_codes: Iterable[str | tuple[str, int]],
    ) -> tuple[tuple[str, int], ...]:
        """Bound and de-duplicate codes; one code fired twice is one fact."""

        seen: dict[str, int] = {}
        for raw in reason_codes:
            if isinstance(raw, (tuple, list)):
                label, count = (list(raw) + [1])[:2]
            else:
                label, count = raw, 1
            code = str(label).strip()[:64]
            if not code or code in seen:
                continue
            try:
                seen[code] = max(1, int(count))
            except (TypeError, ValueError):
                seen[code] = 1
            if len(seen) >= MAX_REASONS_PER_RUN:
                break
        return tuple(seen.items())

    @staticmethod
    def _utc(now: datetime | None) -> datetime:
        instant = now or datetime.now(timezone.utc)
        if instant.tzinfo is None:
            return instant.replace(tzinfo=timezone.utc)
        return instant.astimezone(timezone.utc)

    def _prepare_database(self) -> None:
        ensure_dedicated_storage_directory(self.requested_path.parent, "ledgers")
        migrate_legacy_sqlite(self.requested_path, self.path, category="ledgers")
        secure_private_file(self.path, category="ledgers")
        with self._connection() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS discovery_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    observed_at TEXT NOT NULL,
                    route TEXT NOT NULL,
                    exit_code INTEGER NOT NULL,
                    found_candidate INTEGER NOT NULL CHECK (found_candidate IN (0, 1))
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS discovery_run_reasons (
                    run_id INTEGER NOT NULL REFERENCES discovery_runs (id),
                    observed_at TEXT NOT NULL,
                    reason_code TEXT NOT NULL,
                    candidate_count INTEGER NOT NULL DEFAULT 1
                )
                """
            )
            # Rows written before counting existed default to one, which is the
            # honest reading: the gate fired, and how much it cost is unknown.
            columns = {
                str(row["name"])
                for row in connection.execute(
                    "PRAGMA table_info(discovery_run_reasons)"
                ).fetchall()
            }
            if "candidate_count" not in columns:
                connection.execute(
                    "ALTER TABLE discovery_run_reasons "
                    "ADD COLUMN candidate_count INTEGER NOT NULL DEFAULT 1"
                )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS discovery_runs_observed_idx "
                "ON discovery_runs (observed_at)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS discovery_reasons_observed_idx "
                "ON discovery_run_reasons (observed_at, reason_code)"
            )

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        secure_private_file(self.path, category="ledgers")
        connection = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            yield connection
        finally:
            connection.close()
