"""Transactional daily budget reservations for pipeline side effects."""

from __future__ import annotations

import os
import sqlite3
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable, Iterator, Literal
from uuid import uuid4


MICRO_USD = Decimal("0.000001")
ReservationState = Literal["reserved", "committed", "released"]
_INTEGER_RESOURCES = (
    "scraper_runs",
    "renders",
    "publish_attempts",
    "gpu_seconds",
    "youtube_quota_units",
)
# Recorded for visibility but only capped once a positive ceiling is configured.
_UNCAPPED_BY_DEFAULT_RESOURCES = ("gpu_seconds", "youtube_quota_units")


class BudgetExceeded(RuntimeError):
    """Raised when a reservation would cross a configured daily ceiling."""

    def __init__(self, day: date, resource: str, requested: object, available: object):
        self.day = day
        self.resource = resource
        self.requested = requested
        self.available = available
        super().__init__(
            f"daily {resource} budget exceeded for {day.isoformat()}: "
            f"requested {requested}, available {available}"
        )


@dataclass(frozen=True)
class BudgetAmounts:
    """A bundle of independently limited pipeline resources.

    GPU seconds and YouTube quota units are the two largest real cost drivers
    outside paid scraping, so they are recorded alongside scraper USD.
    """

    scraper_usd: Decimal = Decimal("0")
    scraper_runs: int = 0
    renders: int = 0
    publish_attempts: int = 0
    gpu_seconds: int = 0
    youtube_quota_units: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "scraper_usd", _decimal_usd(self.scraper_usd))
        for field_name in _INTEGER_RESOURCES:
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{field_name} must be a non-negative integer")

    def __add__(self, other: "BudgetAmounts") -> "BudgetAmounts":
        return BudgetAmounts(
            scraper_usd=self.scraper_usd + other.scraper_usd,
            scraper_runs=self.scraper_runs + other.scraper_runs,
            renders=self.renders + other.renders,
            publish_attempts=self.publish_attempts + other.publish_attempts,
            gpu_seconds=self.gpu_seconds + other.gpu_seconds,
            youtube_quota_units=self.youtube_quota_units + other.youtube_quota_units,
        )

    def __sub__(self, other: "BudgetAmounts") -> "BudgetAmounts":
        return BudgetAmounts(
            scraper_usd=self.scraper_usd - other.scraper_usd,
            scraper_runs=self.scraper_runs - other.scraper_runs,
            renders=self.renders - other.renders,
            publish_attempts=self.publish_attempts - other.publish_attempts,
            gpu_seconds=self.gpu_seconds - other.gpu_seconds,
            youtube_quota_units=self.youtube_quota_units - other.youtube_quota_units,
        )

    def as_dict(self) -> dict[str, str | int]:
        return {
            "scraper_usd": format(self.scraper_usd, "f"),
            "scraper_runs": self.scraper_runs,
            "renders": self.renders,
            "publish_attempts": self.publish_attempts,
            "gpu_seconds": self.gpu_seconds,
            "youtube_quota_units": self.youtube_quota_units,
        }


@dataclass(frozen=True)
class DailyCeilings(BudgetAmounts):
    """Hard UTC-day ceilings; zero disables the corresponding resource.

    GPU seconds and YouTube quota units are the exception: no configured
    ceiling exists for them yet, so a zero ceiling leaves them metered but
    uncapped instead of disabled. Give either a positive ceiling to turn it
    into the same hard gate as the other resources.
    """


DailyBudgetLimits = DailyCeilings


@dataclass(frozen=True)
class Reservation:
    reservation_id: str
    day: date
    amounts: BudgetAmounts
    state: ReservationState


@dataclass(frozen=True)
class BudgetSnapshot:
    day: date
    ceilings: DailyCeilings
    committed: BudgetAmounts
    reserved: BudgetAmounts

    @property
    def allocated(self) -> BudgetAmounts:
        return self.committed + self.reserved

    @property
    def available(self) -> BudgetAmounts:
        return BudgetAmounts(
            scraper_usd=max(
                Decimal("0"),
                self.ceilings.scraper_usd - self.allocated.scraper_usd,
            ),
            scraper_runs=max(
                0, self.ceilings.scraper_runs - self.allocated.scraper_runs
            ),
            renders=max(0, self.ceilings.renders - self.allocated.renders),
            publish_attempts=(
                max(
                    0,
                    self.ceilings.publish_attempts
                    - self.allocated.publish_attempts,
                )
            ),
            gpu_seconds=max(0, self.ceilings.gpu_seconds - self.allocated.gpu_seconds),
            youtube_quota_units=max(
                0,
                self.ceilings.youtube_quota_units
                - self.allocated.youtube_quota_units,
            ),
        )


class RunBudget:
    """Private SQLite ledger providing atomic reserve, commit, and release."""

    def __init__(
        self,
        path: Path | str,
        ceilings: DailyCeilings,
        *,
        clock: Callable[[], datetime] | None = None,
        busy_timeout_seconds: float = 30,
        reservation_ttl_seconds: float | None = None,
    ) -> None:
        if busy_timeout_seconds <= 0:
            raise ValueError("busy_timeout_seconds must be positive")
        if reservation_ttl_seconds is not None and reservation_ttl_seconds <= 0:
            raise ValueError("reservation_ttl_seconds must be positive")
        self.ceilings = ceilings
        self.reservation_ttl_seconds = reservation_ttl_seconds
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._busy_timeout_ms = int(busy_timeout_seconds * 1000)
        self.path = _prepare_private_path(Path(path))
        self._prepare_database()

    def reserve(
        self,
        amounts: BudgetAmounts | None = None,
        *,
        scraper_usd: Decimal | str | float | int = Decimal("0"),
        scraper_runs: int = 0,
        renders: int = 0,
        publish_attempts: int = 0,
        gpu_seconds: int = 0,
        youtube_quota_units: int = 0,
        reservation_id: str | None = None,
    ) -> Reservation:
        """Atomically reserve capacity for the current UTC day."""

        request = _coerce_amounts(
            amounts,
            scraper_usd=scraper_usd,
            scraper_runs=scraper_runs,
            renders=renders,
            publish_attempts=publish_attempts,
            gpu_seconds=gpu_seconds,
            youtube_quota_units=youtube_quota_units,
        )
        day = self._utc_day()
        identifier = reservation_id or uuid4().hex
        if not identifier or len(identifier) > 200:
            raise ValueError("reservation_id must contain 1-200 characters")

        with self._transaction() as connection:
            existing = self._reservation_row(connection, identifier)
            if existing is not None:
                reservation = _reservation_from_row(existing)
                if (
                    reservation.day == day
                    and reservation.amounts == request
                    and reservation.state == "reserved"
                ):
                    return reservation
                raise ValueError("reservation_id is already in use")

            snapshot = self._snapshot(connection, day)
            self._assert_capacity(day, request, snapshot.available)
            now = self._utc_now().isoformat()
            values = _database_amounts(request)
            connection.execute(
                """
                INSERT INTO reservations (
                    reservation_id, utc_day, scraper_usd_micros, scraper_runs,
                    renders, publish_attempts, gpu_seconds, youtube_quota_units,
                    state, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'reserved', ?, ?)
                """,
                (identifier, day.isoformat(), *values, now, now),
            )
            self._record_event(connection, identifier, day, "reserve", request, now)

        return Reservation(identifier, day, request, "reserved")

    def check(self, amounts: BudgetAmounts, *, day: date | str | None = None) -> None:
        """Check capacity without mutating the ledger."""

        target_day = self._coerce_day(day)
        with self._connection() as connection:
            snapshot = self._snapshot(connection, target_day)
        self._assert_capacity(target_day, amounts, snapshot.available)

    def commit(
        self,
        reservation_id: str,
        actual: BudgetAmounts | None = None,
    ) -> Reservation:
        """Commit a reservation, optionally replacing it with actual usage."""

        with self._transaction() as connection:
            row = self._reservation_row(connection, reservation_id)
            if row is None:
                raise KeyError(f"unknown reservation: {reservation_id}")
            reservation = _reservation_from_row(row)
            committed = actual or reservation.amounts
            if reservation.state == "committed":
                if committed != reservation.amounts:
                    raise ValueError("reservation is already committed with other amounts")
                return reservation
            if reservation.state == "released":
                raise RuntimeError("cannot commit a released reservation")

            snapshot = self._snapshot(
                connection,
                reservation.day,
                exclude_reservation_id=reservation_id,
            )
            self._assert_capacity(reservation.day, committed, snapshot.available)
            now = self._utc_now().isoformat()
            values = _database_amounts(committed)
            connection.execute(
                """
                UPDATE reservations
                SET scraper_usd_micros = ?, scraper_runs = ?, renders = ?,
                    publish_attempts = ?, gpu_seconds = ?, youtube_quota_units = ?,
                    state = 'committed', updated_at = ?
                WHERE reservation_id = ? AND state = 'reserved'
                """,
                (*values, now, reservation_id),
            )
            self._record_event(
                connection, reservation_id, reservation.day, "commit", committed, now
            )

        return Reservation(reservation_id, reservation.day, committed, "committed")

    def correct_committed_overreservation(
        self,
        reservation_id: str,
        actual: BudgetAmounts,
    ) -> Reservation:
        """Decrease proven over-accounting without reopening a committed entry."""

        with self._transaction() as connection:
            row = self._reservation_row(connection, reservation_id)
            if row is None:
                raise KeyError(f"unknown reservation: {reservation_id}")
            reservation = _reservation_from_row(row)
            if reservation.state != "committed":
                raise RuntimeError("only a committed reservation can be corrected")
            if not _amounts_fit_within(actual, reservation.amounts):
                raise ValueError("a correction cannot increase committed amounts")
            if actual == reservation.amounts:
                return reservation

            now = self._utc_now().isoformat()
            values = _database_amounts(actual)
            connection.execute(
                """
                UPDATE reservations
                SET scraper_usd_micros = ?, scraper_runs = ?, renders = ?,
                    publish_attempts = ?, gpu_seconds = ?, youtube_quota_units = ?,
                    updated_at = ?
                WHERE reservation_id = ? AND state = 'committed'
                """,
                (*values, now, reservation_id),
            )
            self._record_event(
                connection, reservation_id, reservation.day, "commit", actual, now
            )

        return Reservation(reservation_id, reservation.day, actual, "committed")

    def release(self, reservation_id: str) -> Reservation:
        """Release unused capacity. Releasing the same reservation is idempotent."""

        with self._transaction() as connection:
            row = self._reservation_row(connection, reservation_id)
            if row is None:
                raise KeyError(f"unknown reservation: {reservation_id}")
            reservation = _reservation_from_row(row)
            if reservation.state == "released":
                return reservation
            if reservation.state == "committed":
                raise RuntimeError("cannot release a committed reservation")
            now = self._utc_now().isoformat()
            connection.execute(
                """
                UPDATE reservations SET state = 'released', updated_at = ?
                WHERE reservation_id = ? AND state = 'reserved'
                """,
                (now, reservation_id),
            )
            self._record_event(
                connection,
                reservation_id,
                reservation.day,
                "release",
                reservation.amounts,
                now,
            )

        return Reservation(
            reservation.reservation_id,
            reservation.day,
            reservation.amounts,
            "released",
        )

    def usage(self, day: date | str | None = None) -> BudgetSnapshot:
        """Return committed and currently reserved capacity for one UTC day."""

        target_day = self._coerce_day(day)
        with self._connection() as connection:
            return self._snapshot(connection, target_day)

    def reservation(self, reservation_id: str) -> Reservation | None:
        with self._connection() as connection:
            row = self._reservation_row(connection, reservation_id)
        return _reservation_from_row(row) if row is not None else None

    def _prepare_database(self) -> None:
        with self._connection() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS reservations (
                    reservation_id TEXT PRIMARY KEY,
                    utc_day TEXT NOT NULL,
                    scraper_usd_micros INTEGER NOT NULL CHECK (scraper_usd_micros >= 0),
                    scraper_runs INTEGER NOT NULL CHECK (scraper_runs >= 0),
                    renders INTEGER NOT NULL CHECK (renders >= 0),
                    publish_attempts INTEGER NOT NULL CHECK (publish_attempts >= 0),
                    gpu_seconds INTEGER NOT NULL DEFAULT 0 CHECK (gpu_seconds >= 0),
                    youtube_quota_units INTEGER NOT NULL DEFAULT 0
                        CHECK (youtube_quota_units >= 0),
                    state TEXT NOT NULL CHECK (state IN ('reserved', 'committed', 'released')),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS reservations_day_state_idx
                ON reservations (utc_day, state);
                CREATE TABLE IF NOT EXISTS reservation_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    reservation_id TEXT NOT NULL,
                    utc_day TEXT NOT NULL,
                    action TEXT NOT NULL CHECK (action IN ('reserve', 'commit', 'release')),
                    scraper_usd_micros INTEGER NOT NULL,
                    scraper_runs INTEGER NOT NULL,
                    renders INTEGER NOT NULL,
                    publish_attempts INTEGER NOT NULL,
                    gpu_seconds INTEGER NOT NULL DEFAULT 0,
                    youtube_quota_units INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (reservation_id) REFERENCES reservations (reservation_id)
                );
                """
            )
            self._add_missing_resource_columns(connection)

    @staticmethod
    def _add_missing_resource_columns(connection: sqlite3.Connection) -> None:
        """Widen a ledger written before GPU and YouTube quota metering existed."""

        for table in ("reservations", "reservation_events"):
            present = {
                str(row["name"])
                for row in connection.execute(f"PRAGMA table_info({table})")
            }
            for column in _UNCAPPED_BY_DEFAULT_RESOURCES:
                if column not in present:
                    connection.execute(
                        f"ALTER TABLE {table} "
                        f"ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0"
                    )

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(
            self.path,
            timeout=self._busy_timeout_ms / 1000,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute(f"PRAGMA busy_timeout = {self._busy_timeout_ms}")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = FULL")
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            yield connection
        finally:
            connection.close()
            _secure_sqlite_files(self.path)

    def _snapshot(
        self,
        connection: sqlite3.Connection,
        day: date,
        *,
        exclude_reservation_id: str | None = None,
    ) -> BudgetSnapshot:
        rows = connection.execute(
            """
            SELECT state,
                   COALESCE(SUM(scraper_usd_micros), 0) AS scraper_usd_micros,
                   COALESCE(SUM(scraper_runs), 0) AS scraper_runs,
                   COALESCE(SUM(renders), 0) AS renders,
                   COALESCE(SUM(publish_attempts), 0) AS publish_attempts,
                   COALESCE(SUM(gpu_seconds), 0) AS gpu_seconds,
                   COALESCE(SUM(youtube_quota_units), 0) AS youtube_quota_units
            FROM reservations
            WHERE utc_day = ? AND state IN ('reserved', 'committed')
              AND (? IS NULL OR reservation_id != ?)
              AND (state = 'committed' OR ? IS NULL OR created_at >= ?)
            GROUP BY state
            """,
            (
                day.isoformat(),
                exclude_reservation_id,
                exclude_reservation_id,
                self._stale_reservation_cutoff(),
                self._stale_reservation_cutoff(),
            ),
        ).fetchall()
        totals = {row["state"]: _amounts_from_row(row) for row in rows}
        return BudgetSnapshot(
            day=day,
            ceilings=self.ceilings,
            committed=totals.get("committed", BudgetAmounts()),
            reserved=totals.get("reserved", BudgetAmounts()),
        )

    @staticmethod
    def _reservation_row(
        connection: sqlite3.Connection, reservation_id: str
    ) -> sqlite3.Row | None:
        return connection.execute(
            "SELECT * FROM reservations WHERE reservation_id = ?",
            (reservation_id,),
        ).fetchone()

    @staticmethod
    def _record_event(
        connection: sqlite3.Connection,
        reservation_id: str,
        day: date,
        action: str,
        amounts: BudgetAmounts,
        timestamp: str,
    ) -> None:
        connection.execute(
            """
            INSERT INTO reservation_events (
                reservation_id, utc_day, action, scraper_usd_micros,
                scraper_runs, renders, publish_attempts, gpu_seconds,
                youtube_quota_units, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                reservation_id,
                day.isoformat(),
                action,
                *_database_amounts(amounts),
                timestamp,
            ),
        )

    def _stale_reservation_cutoff(self) -> str | None:
        """Oldest ``created_at`` a reservation may have and still hold capacity.

        A process killed before it could commit or release leaves its row in the
        ``reserved`` state forever, silently holding a slice of the day's
        ceiling. Callers that know every run they start is terminated within a
        bounded time pass ``reservation_ttl_seconds`` so those orphans stop
        counting. The row itself is left untouched, so a still-running owner can
        commit normally; committing re-checks the ceiling either way.
        """

        if self.reservation_ttl_seconds is None:
            return None
        cutoff = self._utc_now() - timedelta(seconds=self.reservation_ttl_seconds)
        return cutoff.isoformat()

    def _utc_now(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None:
            raise ValueError("budget clock must return a timezone-aware datetime")
        return now.astimezone(timezone.utc)

    def _utc_day(self) -> date:
        return self._utc_now().date()

    def _coerce_day(self, value: date | str | None) -> date:
        if value is None:
            return self._utc_day()
        if isinstance(value, datetime):
            if value.tzinfo is None:
                raise ValueError("datetime day must be timezone-aware")
            return value.astimezone(timezone.utc).date()
        if isinstance(value, date):
            return value
        return date.fromisoformat(value)

    def _assert_capacity(
        self, day: date, requested: BudgetAmounts, available: BudgetAmounts
    ) -> None:
        resources = (
            ("scraper USD", requested.scraper_usd, available.scraper_usd),
            ("scraper runs", requested.scraper_runs, available.scraper_runs),
            ("renders", requested.renders, available.renders),
            (
                "publish attempts",
                requested.publish_attempts,
                available.publish_attempts,
            ),
        )
        metered = (
            ("GPU seconds", "gpu_seconds"),
            ("YouTube quota units", "youtube_quota_units"),
        )
        for name, requested_value, available_value in resources:
            if requested_value > available_value:
                raise BudgetExceeded(day, name, requested_value, available_value)
        for name, field_name in metered:
            # A zero ceiling records the resource without capping it, because no
            # operator-facing ceiling for these two exists yet.
            if not getattr(self.ceilings, field_name):
                continue
            requested_value = getattr(requested, field_name)
            available_value = getattr(available, field_name)
            if requested_value > available_value:
                raise BudgetExceeded(day, name, requested_value, available_value)


RunBudgetLedger = RunBudget


def _coerce_amounts(
    amounts: BudgetAmounts | None,
    *,
    scraper_usd: Decimal | str | float | int,
    scraper_runs: int,
    renders: int,
    publish_attempts: int,
    gpu_seconds: int,
    youtube_quota_units: int,
) -> BudgetAmounts:
    keyword_amounts = BudgetAmounts(
        scraper_usd=scraper_usd,
        scraper_runs=scraper_runs,
        renders=renders,
        publish_attempts=publish_attempts,
        gpu_seconds=gpu_seconds,
        youtube_quota_units=youtube_quota_units,
    )
    if amounts is not None and keyword_amounts != BudgetAmounts():
        raise ValueError("pass either amounts or resource keyword values, not both")
    return amounts or keyword_amounts


def _decimal_usd(value: Decimal | str | float | int) -> Decimal:
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("scraper_usd must be a finite non-negative amount") from exc
    if not amount.is_finite() or amount < 0:
        raise ValueError("scraper_usd must be a finite non-negative amount")
    if amount != amount.quantize(MICRO_USD):
        raise ValueError("scraper_usd supports at most six decimal places")
    return amount.quantize(MICRO_USD)


def _amounts_fit_within(actual: BudgetAmounts, ceiling: BudgetAmounts) -> bool:
    return actual.scraper_usd <= ceiling.scraper_usd and all(
        getattr(actual, field_name) <= getattr(ceiling, field_name)
        for field_name in _INTEGER_RESOURCES
    )


def _database_amounts(amounts: BudgetAmounts) -> tuple[int, int, int, int, int, int]:
    return (
        int(amounts.scraper_usd / MICRO_USD),
        amounts.scraper_runs,
        amounts.renders,
        amounts.publish_attempts,
        amounts.gpu_seconds,
        amounts.youtube_quota_units,
    )


def _amounts_from_row(row: sqlite3.Row) -> BudgetAmounts:
    return BudgetAmounts(
        scraper_usd=Decimal(row["scraper_usd_micros"]) * MICRO_USD,
        scraper_runs=int(row["scraper_runs"]),
        renders=int(row["renders"]),
        publish_attempts=int(row["publish_attempts"]),
        gpu_seconds=int(row["gpu_seconds"]),
        youtube_quota_units=int(row["youtube_quota_units"]),
    )


def _reservation_from_row(row: sqlite3.Row) -> Reservation:
    return Reservation(
        reservation_id=str(row["reservation_id"]),
        day=date.fromisoformat(str(row["utc_day"])),
        amounts=_amounts_from_row(row),
        state=row["state"],
    )


def _prepare_private_path(raw_path: Path) -> Path:
    expanded = raw_path.expanduser()
    if expanded.is_symlink() or expanded.parent.is_symlink():
        raise ValueError("run budget database path must not use a symlink")
    parent = expanded.parent.resolve()
    parent.mkdir(parents=True, exist_ok=True)
    parent.chmod(0o700)
    path = parent / expanded.name
    if path.exists():
        metadata = path.stat()
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError("run budget database must be a regular file")
        if hasattr(os, "getuid") and metadata.st_uid != os.getuid():
            raise PermissionError("run budget database must be owned by the current user")
    flags = os.O_RDWR | os.O_CREAT
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    os.close(fd)
    path.chmod(0o600)
    return path


def _secure_sqlite_files(path: Path) -> None:
    for candidate in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
        if candidate.exists() and not candidate.is_symlink():
            try:
                candidate.chmod(0o600)
            except FileNotFoundError:
                # WAL sidecars disappear when the last concurrent connection closes.
                pass
