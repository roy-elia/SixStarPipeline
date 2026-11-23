"""Hard spending cap for Claude API requests.

Every request reserves its worst-case cost before it is sent and settles from
the response's usage afterwards. A request whose outcome is unknown settles at
the full reservation, and a reservation nobody settled keeps counting at its
full amount forever, so the ledger can overstate spend but never understate it.

Months and days are UTC. The ledger copies the private-path, 0600,
symlink-refusing and ``BEGIN IMMEDIATE`` handling of ``services/run_budget.py``
so concurrent workers serialise on the same SQLite file.
"""

from __future__ import annotations

import calendar
import json
import os
import sqlite3
import stat
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import Any, Callable, Iterator, Literal, Mapping
from uuid import uuid4

MICRO_USD = Decimal("0.000001")
MILLION = Decimal(1_000_000)

# Pinned prices in USD per million tokens. Source: Anthropic API pricing for
# Claude Sonnet 5.5 and Claude Haiku 5.5 as recorded on 2026-10-10
# (https://platform.claude.com/docs/en/about-claude/pricing). A test pins every
# value; change them only together with that test and a dated note.
PRICING_SOURCE = "https://platform.claude.com/docs/en/about-claude/pricing"
PRICING_RECORDED_ON = date(2026, 10, 10)

# Haiku 5.5 never runs above this many prompt tokens here. Above it the higher
# long-context rate applies to every token in the request.
HAIKU_MAX_PROMPT_TOKENS = 100_000

# Haiku 5.5 downscales any image above this many visual tokens, so it is a safe
# per-image ceiling for the worst-case estimate.
IMAGE_TOKEN_CEILING = 4_784

CacheTtl = Literal["5m", "1h"]
NOTIFICATION_THRESHOLDS = (50, 80, 95)


@dataclass(frozen=True)
class TokenPrices:
    """USD per million tokens for one pricing tier."""

    input: Decimal
    output: Decimal
    cache_write_5m: Decimal
    cache_write_1h: Decimal
    cache_read: Decimal


@dataclass(frozen=True)
class ModelPricing:
    standard: TokenPrices
    # Applies to every token once a prompt exceeds long_context_threshold.
    long_context: TokenPrices | None = None
    long_context_threshold: int | None = None
    # Requests whose worst-case prompt estimate exceeds this are refused.
    max_prompt_tokens: int | None = None

    def tier_for(self, prompt_tokens: int) -> TokenPrices:
        if (
            self.long_context is not None
            and self.long_context_threshold is not None
            and prompt_tokens > self.long_context_threshold
        ):
            return self.long_context
        return self.standard


def _prices(*values: str) -> TokenPrices:
    return TokenPrices(*(Decimal(value) for value in values))


PRICING: Mapping[str, ModelPricing] = {
    # Claude Opus 5.5 added 2026-10-15 from the same page, for the metadata
    # engine's weekly analyst: $4 in, $20 out, cache writes $5 (5m) / $8 (1h),
    # cache reads 0.05x input.
    "claude-opus-5-5": ModelPricing(
        standard=_prices("4.00", "20.00", "5.00", "8.00", "0.20"),
    ),
    "claude-sonnet-5-5": ModelPricing(
        standard=_prices("2.00", "10.00", "2.50", "4.00", "0.10"),
    ),
    "claude-haiku-5-5": ModelPricing(
        standard=_prices("0.10", "0.50", "0.125", "0.20", "0.01"),
        long_context=_prices("0.50", "2.50", "0.625", "1.00", "0.05"),
        long_context_threshold=HAIKU_MAX_PROMPT_TOKENS,
        max_prompt_tokens=HAIKU_MAX_PROMPT_TOKENS,
    ),
}


class ApiSpendBlocked(RuntimeError):
    """A Claude API request was not sent because spending could not be bounded."""

    reason = "api_spend_blocked"


class ApiBudgetExhausted(ApiSpendBlocked):
    """Reserving the request's worst-case cost would cross a hard limit."""

    reason = "api_budget_exhausted"

    def __init__(self, scope: str, requested: Decimal, available: Decimal) -> None:
        self.scope = scope
        self.requested = requested
        self.available = available
        super().__init__(
            f"{scope} Claude API budget exhausted: worst case ${requested} "
            f"exceeds the ${available} remaining"
        )


class ApiSpendUnavailable(ApiSpendBlocked):
    """Fail-closed refusal: unknown model, missing price, or unreadable ledger."""

    reason = "api_spend_unavailable"


class PromptTooLarge(ApiSpendBlocked):
    """The worst-case prompt exceeds the model's allowed prompt size."""

    reason = "api_prompt_too_large"


@dataclass(frozen=True)
class SpendLimits:
    monthly_usd: Decimal
    daily_usd: Decimal
    run_usd: Decimal

    def __post_init__(self) -> None:
        for name in ("monthly_usd", "daily_usd", "run_usd"):
            value = _usd(getattr(self, name))
            if value <= 0:
                raise ValueError(f"{name} must be positive")
            object.__setattr__(self, name, value)


@dataclass(frozen=True)
class RequestEstimate:
    model: str
    prompt_tokens: int
    max_output_tokens: int
    cost_usd: Decimal


@dataclass(frozen=True)
class UsageCost:
    input_tokens: int
    output_tokens: int
    cache_creation_input_tokens: int
    cache_read_input_tokens: int
    cost_usd: Decimal


@dataclass(frozen=True)
class SpendReservation:
    reservation_id: str
    run_id: str
    model: str
    amount_usd: Decimal


@dataclass(frozen=True)
class SpendStatus:
    month: str
    now: datetime
    limits: SpendLimits
    settled_usd: Decimal
    stale_usd: Decimal
    reserved_usd: Decimal
    today_usd: Decimal
    request_count: int
    notified_thresholds: tuple[int, ...]

    @property
    def spent_usd(self) -> Decimal:
        """Settled spend plus stale reservations, which count as spent."""

        return self.settled_usd + self.stale_usd

    @property
    def allocated_usd(self) -> Decimal:
        return self.spent_usd + self.reserved_usd

    @property
    def remaining_usd(self) -> Decimal:
        return max(Decimal("0"), self.limits.monthly_usd - self.allocated_usd)

    @property
    def remaining_today_usd(self) -> Decimal:
        return max(Decimal("0"), self.limits.daily_usd - self.today_usd)

    @property
    def projected_month_end_usd(self) -> Decimal:
        start = datetime(self.now.year, self.now.month, 1, tzinfo=timezone.utc)
        days_in_month = calendar.monthrange(self.now.year, self.now.month)[1]
        elapsed_days = Decimal(
            str(max((self.now - start).total_seconds(), 3600) / 86400)
        )
        projected = self.allocated_usd / elapsed_days * Decimal(days_in_month)
        return projected.quantize(Decimal("0.01"), rounding=ROUND_CEILING)

    def as_dict(self) -> dict[str, Any]:
        return {
            "month": self.month,
            "monthly_budget_usd": _fmt(self.limits.monthly_usd),
            "daily_budget_usd": _fmt(self.limits.daily_usd),
            "run_budget_usd": _fmt(self.limits.run_usd),
            "spent_usd": _fmt(self.spent_usd),
            "stale_reserved_usd": _fmt(self.stale_usd),
            "reserved_usd": _fmt(self.reserved_usd),
            "remaining_usd": _fmt(self.remaining_usd),
            "today_usd": _fmt(self.today_usd),
            "remaining_today_usd": _fmt(self.remaining_today_usd),
            "projected_month_end_usd": _fmt(self.projected_month_end_usd),
            "request_count": self.request_count,
            "notified_thresholds": list(self.notified_thresholds),
        }


@dataclass(frozen=True)
class Settlement:
    amount_usd: Decimal
    # Monthly thresholds (percent) this settlement crossed for the first time.
    crossed_thresholds: tuple[int, ...]


def pricing_for(model: str) -> ModelPricing:
    pricing = PRICING.get(model)
    if pricing is None:
        raise ApiSpendUnavailable(f"no pinned price for model {model!r}")
    return pricing


def estimate_request(
    *,
    model: str,
    texts: list[str],
    image_count: int,
    max_output_tokens: int,
    cache_ttl: CacheTtl | None,
) -> RequestEstimate:
    """Worst-case cost of one request, before it is sent.

    Each UTF-8 byte counts as one token, which no tokenizer exceeds, and each
    image counts as the downscaling ceiling. Every input token is priced at the
    highest cache-write rate the request can trigger.
    """

    pricing = pricing_for(model)
    if image_count < 0 or max_output_tokens <= 0:
        raise ValueError("image_count must be >= 0 and max_output_tokens > 0")
    prompt_tokens = sum(len(text.encode("utf-8")) for text in texts)
    prompt_tokens += image_count * IMAGE_TOKEN_CEILING
    if pricing.max_prompt_tokens is not None and prompt_tokens > pricing.max_prompt_tokens:
        raise PromptTooLarge(
            f"worst-case prompt of {prompt_tokens} tokens exceeds the "
            f"{pricing.max_prompt_tokens}-token limit for {model}"
        )
    prices = pricing.tier_for(prompt_tokens)
    input_rate = {
        None: prices.input,
        "5m": max(prices.input, prices.cache_write_5m),
        "1h": max(prices.input, prices.cache_write_5m, prices.cache_write_1h),
    }[cache_ttl]
    cost = (
        Decimal(prompt_tokens) * input_rate
        + Decimal(max_output_tokens) * prices.output
    ) / MILLION
    return RequestEstimate(
        model=model,
        prompt_tokens=prompt_tokens,
        max_output_tokens=max_output_tokens,
        cost_usd=_round_up(cost),
    )


def cost_from_usage(model: str, usage: Any, *, cache_ttl: CacheTtl | None) -> UsageCost:
    """Actual cost from a response's usage block.

    Cache writes are split by TTL when the response reports the split; otherwise
    every cache-write token is priced at the highest rate the request allowed.
    """

    pricing = pricing_for(model)
    input_tokens = _usage_int(usage, "input_tokens")
    output_tokens = _usage_int(usage, "output_tokens")
    cache_write = _usage_int(usage, "cache_creation_input_tokens")
    cache_read = _usage_int(usage, "cache_read_input_tokens")
    prompt_tokens = input_tokens + cache_write + cache_read
    prices = pricing.tier_for(prompt_tokens)
    breakdown = _usage_field(usage, "cache_creation")
    write_5m = _usage_int(breakdown, "ephemeral_5m_input_tokens") if breakdown else 0
    write_1h = _usage_int(breakdown, "ephemeral_1h_input_tokens") if breakdown else 0
    if write_5m + write_1h != cache_write:
        fallback_rate = prices.cache_write_1h if cache_ttl == "1h" else prices.cache_write_5m
        write_cost = Decimal(cache_write) * fallback_rate
    else:
        write_cost = (
            Decimal(write_5m) * prices.cache_write_5m
            + Decimal(write_1h) * prices.cache_write_1h
        )
    cost = (
        Decimal(input_tokens) * prices.input
        + Decimal(output_tokens) * prices.output
        + write_cost
        + Decimal(cache_read) * prices.cache_read
    ) / MILLION
    return UsageCost(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_creation_input_tokens=cache_write,
        cache_read_input_tokens=cache_read,
        cost_usd=_round_up(cost),
    )


# A pipeline run is one process, so the process gets one run id unless the
# entry point names the run explicitly.
_PROCESS_RUN_ID = f"process-{os.getpid()}-{uuid4().hex[:12]}"
_current_run_id: ContextVar[str | None] = ContextVar("api_spend_run_id", default=None)


def current_run_id() -> str:
    return _current_run_id.get() or _PROCESS_RUN_ID


def set_current_run_id(run_id: str) -> None:
    if not run_id or len(run_id) > 200:
        raise ValueError("run_id must contain 1-200 characters")
    _current_run_id.set(run_id)


class ApiSpendLedger:
    """Private SQLite ledger with atomic reserve and settle."""

    def __init__(
        self,
        path: Path | str,
        limits: SpendLimits,
        *,
        clock: Callable[[], datetime] | None = None,
        busy_timeout_seconds: float = 30,
        stale_after_seconds: float = 900,
        read_only: bool = False,
    ) -> None:
        if busy_timeout_seconds <= 0 or stale_after_seconds <= 0:
            raise ValueError("timeouts must be positive")
        self.limits = limits
        self.stale_after_seconds = stale_after_seconds
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._busy_timeout_ms = int(busy_timeout_seconds * 1000)
        self.read_only = read_only
        try:
            if read_only:
                self.path = _existing_private_path(Path(path))
            else:
                self.path = _prepare_private_path(Path(path))
                self._prepare_database()
        except (OSError, sqlite3.Error, ValueError) as exc:
            raise ApiSpendUnavailable(f"API spend ledger is unreadable: {exc}") from exc

    def reserve(
        self,
        estimate: RequestEstimate,
        *,
        run_id: str | None = None,
        purpose: str = "",
    ) -> SpendReservation:
        """Reserve the worst-case cost, or raise without sending anything."""

        pricing_for(estimate.model)
        run = run_id or current_run_id()
        amount = _usd(estimate.cost_usd)
        now = self._utc_now()
        identifier = uuid4().hex
        try:
            with self._transaction() as connection:
                month_total = self._allocated(connection, "utc_month", _month(now))
                day_total = self._allocated(connection, "utc_day", now.date().isoformat())
                run_total = self._allocated(connection, "run_id", run)
                for scope, limit, total in (
                    ("monthly", self.limits.monthly_usd, month_total),
                    ("daily", self.limits.daily_usd, day_total),
                    ("run", self.limits.run_usd, run_total),
                ):
                    available = max(Decimal("0"), limit - total)
                    if amount > available:
                        raise ApiBudgetExhausted(scope, amount, available)
                connection.execute(
                    """
                    INSERT INTO requests (
                        reservation_id, run_id, model, purpose, utc_month, utc_day,
                        reserved_micros, settled_micros, state, outcome,
                        usage_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, 'reserved', NULL, NULL, ?, ?)
                    """,
                    (
                        identifier,
                        run,
                        estimate.model,
                        purpose[:80],
                        _month(now),
                        now.date().isoformat(),
                        _micros(amount),
                        now.isoformat(),
                        now.isoformat(),
                    ),
                )
        except sqlite3.Error as exc:
            raise ApiSpendUnavailable(f"API spend ledger is unreadable: {exc}") from exc
        return SpendReservation(identifier, run, estimate.model, amount)

    def settle(self, reservation: SpendReservation, usage_cost: UsageCost) -> Settlement:
        """Replace the reservation with the cost the response reported."""

        usage = {
            "input_tokens": usage_cost.input_tokens,
            "output_tokens": usage_cost.output_tokens,
            "cache_creation_input_tokens": usage_cost.cache_creation_input_tokens,
            "cache_read_input_tokens": usage_cost.cache_read_input_tokens,
        }
        return self._finish(reservation, _usd(usage_cost.cost_usd), "usage", usage)

    def settle_unknown(self, reservation: SpendReservation, outcome: str) -> Settlement:
        """The request may have been billed: keep the full reservation."""

        return self._finish(reservation, reservation.amount_usd, outcome[:80], None)

    def status(self) -> SpendStatus:
        now = self._utc_now()
        month = _month(now)
        cutoff = self._stale_cutoff(now)
        try:
            with self._connection() as connection:
                row = connection.execute(
                    """
                    SELECT
                      COALESCE(SUM(CASE WHEN state = 'settled' THEN settled_micros END), 0) AS settled,
                      COALESCE(SUM(CASE WHEN state = 'reserved' AND created_at < ? THEN reserved_micros END), 0) AS stale,
                      COALESCE(SUM(CASE WHEN state = 'reserved' AND created_at >= ? THEN reserved_micros END), 0) AS reserved,
                      COUNT(*) AS requests
                    FROM requests WHERE utc_month = ?
                    """,
                    (cutoff, cutoff, month),
                ).fetchone()
                today = self._allocated(connection, "utc_day", now.date().isoformat())
                notified = tuple(
                    int(item["threshold_pct"])
                    for item in connection.execute(
                        "SELECT threshold_pct FROM notifications WHERE utc_month = ? "
                        "ORDER BY threshold_pct",
                        (month,),
                    )
                )
        except sqlite3.Error as exc:
            raise ApiSpendUnavailable(f"API spend ledger is unreadable: {exc}") from exc
        return SpendStatus(
            month=month,
            now=now,
            limits=self.limits,
            settled_usd=_from_micros(row["settled"]),
            stale_usd=_from_micros(row["stale"]),
            reserved_usd=_from_micros(row["reserved"]),
            today_usd=today,
            request_count=int(row["requests"]),
            notified_thresholds=notified,
        )

    def run_summary(self, run_id: str) -> dict[str, Any]:
        """Cost and token usage recorded for one run id."""

        try:
            with self._connection() as connection:
                rows = connection.execute(
                    "SELECT state, reserved_micros, settled_micros, usage_json, outcome "
                    "FROM requests WHERE run_id = ?",
                    (run_id,),
                ).fetchall()
        except sqlite3.Error as exc:
            raise ApiSpendUnavailable(f"API spend ledger is unreadable: {exc}") from exc
        totals = {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0,
        }
        charged = 0
        unknown_outcomes = 0
        for row in rows:
            if row["state"] == "settled":
                charged += int(row["settled_micros"])
            else:
                charged += int(row["reserved_micros"])
            if row["usage_json"]:
                for name, value in json.loads(row["usage_json"]).items():
                    if name in totals:
                        totals[name] += int(value)
            elif row["state"] == "settled":
                unknown_outcomes += 1
        return {
            "requests": len(rows),
            "charged_usd": _fmt(_from_micros(charged)),
            "unknown_outcomes_charged_in_full": unknown_outcomes,
            **totals,
        }

    def run_headroom(self) -> Decimal:
        """Largest amount a newly started run could still spend today."""

        status = self.status()
        return min(
            self.limits.run_usd,
            status.remaining_usd,
            status.remaining_today_usd,
        )

    def _finish(
        self,
        reservation: SpendReservation,
        amount: Decimal,
        outcome: str,
        usage: dict[str, int] | None,
    ) -> Settlement:
        now = self._utc_now().isoformat()
        try:
            with self._transaction() as connection:
                row = connection.execute(
                    "SELECT state, utc_month FROM requests WHERE reservation_id = ?",
                    (reservation.reservation_id,),
                ).fetchone()
                if row is None:
                    raise ApiSpendUnavailable("unknown API spend reservation")
                if row["state"] != "reserved":
                    raise ValueError("API spend reservation is already settled")
                connection.execute(
                    """
                    UPDATE requests SET state = 'settled', settled_micros = ?,
                        outcome = ?, usage_json = ?, updated_at = ?
                    WHERE reservation_id = ?
                    """,
                    (
                        _micros(amount),
                        outcome,
                        json.dumps(usage, sort_keys=True) if usage is not None else None,
                        now,
                        reservation.reservation_id,
                    ),
                )
                crossed = self._claim_thresholds(connection, str(row["utc_month"]), now)
        except sqlite3.Error as exc:
            raise ApiSpendUnavailable(f"API spend ledger is unreadable: {exc}") from exc
        return Settlement(amount, tuple(crossed))

    def _claim_thresholds(
        self, connection: sqlite3.Connection, month: str, now: str
    ) -> list[int]:
        """Record each newly crossed threshold once per month, inside the settle."""

        allocated = self._allocated(connection, "utc_month", month)
        crossed: list[int] = []
        for threshold in NOTIFICATION_THRESHOLDS:
            if allocated * 100 < self.limits.monthly_usd * threshold:
                continue
            cursor = connection.execute(
                "INSERT OR IGNORE INTO notifications (utc_month, threshold_pct, created_at) "
                "VALUES (?, ?, ?)",
                (month, threshold, now),
            )
            if cursor.rowcount:
                crossed.append(threshold)
        return crossed

    def _allocated(self, connection: sqlite3.Connection, column: str, value: str) -> Decimal:
        """Settled cost plus every unsettled reservation, stale or not."""

        if column not in {"utc_month", "utc_day", "run_id"}:
            raise ValueError("unsupported allocation scope")
        row = connection.execute(
            f"""
            SELECT COALESCE(SUM(
              CASE WHEN state = 'settled' THEN settled_micros ELSE reserved_micros END
            ), 0) AS total
            FROM requests WHERE {column} = ?
            """,
            (value,),
        ).fetchone()
        return _from_micros(row["total"])

    def _stale_cutoff(self, now: datetime) -> str:
        return (now - timedelta(seconds=self.stale_after_seconds)).isoformat()

    def _prepare_database(self) -> None:
        with self._transaction() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS requests (
                    reservation_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    model TEXT NOT NULL,
                    purpose TEXT NOT NULL DEFAULT '',
                    utc_month TEXT NOT NULL,
                    utc_day TEXT NOT NULL,
                    reserved_micros INTEGER NOT NULL CHECK (reserved_micros >= 0),
                    settled_micros INTEGER CHECK (settled_micros >= 0),
                    state TEXT NOT NULL CHECK (state IN ('reserved', 'settled')),
                    outcome TEXT,
                    usage_json TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            for column in ("utc_month", "utc_day", "run_id"):
                connection.execute(
                    f"CREATE INDEX IF NOT EXISTS requests_{column} ON requests ({column})"
                )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS notifications (
                    utc_month TEXT NOT NULL,
                    threshold_pct INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (utc_month, threshold_pct)
                )
                """
            )

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        if self.read_only:
            raise ApiSpendUnavailable("API spend ledger was opened read-only")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        if self.read_only:
            connection = sqlite3.connect(
                f"file:{self.path}?mode=ro",
                uri=True,
                timeout=self._busy_timeout_ms / 1000,
                isolation_level=None,
            )
        else:
            connection = sqlite3.connect(
                self.path,
                timeout=self._busy_timeout_ms / 1000,
                isolation_level=None,
            )
        connection.row_factory = sqlite3.Row
        try:
            connection.execute(f"PRAGMA busy_timeout = {self._busy_timeout_ms}")
            if not self.read_only:
                connection.execute("PRAGMA journal_mode = WAL")
                connection.execute("PRAGMA synchronous = FULL")
            yield connection
        finally:
            connection.close()
            if not self.read_only:
                _secure_sqlite_files(self.path)

    def _utc_now(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None:
            raise ValueError("spend clock must return a timezone-aware datetime")
        return now.astimezone(timezone.utc)


def ledger_from_settings(
    settings: Any,
    *,
    clock: Callable[[], datetime] | None = None,
    read_only: bool = False,
) -> ApiSpendLedger:
    return ApiSpendLedger(
        settings.anthropic_spend_ledger_path,
        SpendLimits(
            monthly_usd=settings.anthropic_monthly_budget_usd,
            daily_usd=settings.anthropic_daily_budget_usd,
            run_usd=settings.anthropic_run_budget_usd,
        ),
        stale_after_seconds=settings.anthropic_reservation_stale_seconds,
        clock=clock,
        read_only=read_only,
    )


def read_status(
    settings: Any, *, clock: Callable[[], datetime] | None = None
) -> SpendStatus | None:
    """Read-only status for reports; None when no ledger exists yet."""

    path = Path(settings.anthropic_spend_ledger_path).expanduser()
    if not path.exists() and not path.is_symlink():
        return None
    return ledger_from_settings(settings, clock=clock, read_only=True).status()


def _month(now: datetime) -> str:
    return f"{now.year:04d}-{now.month:02d}"


def _usage_field(usage: Any, name: str) -> Any:
    if usage is None:
        return None
    if isinstance(usage, Mapping):
        return usage.get(name)
    return getattr(usage, name, None)


def _usage_int(usage: Any, name: str) -> int:
    value = _usage_field(usage, name)
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ApiSpendUnavailable(f"usage field {name} is not a token count")
    return value


def _usd(value: Decimal | str | int | float) -> Decimal:
    amount = Decimal(str(value))
    if not amount.is_finite() or amount < 0:
        raise ValueError("USD amounts must be finite and non-negative")
    return _round_up(amount)


def _round_up(value: Decimal) -> Decimal:
    return value.quantize(MICRO_USD, rounding=ROUND_CEILING)


def _micros(value: Decimal) -> int:
    return int(_usd(value) / MICRO_USD)


def _from_micros(value: int | None) -> Decimal:
    return (Decimal(int(value or 0)) * MICRO_USD).quantize(MICRO_USD)


def _fmt(value: Decimal) -> str:
    return format(value.quantize(Decimal("0.0001"), rounding=ROUND_CEILING), "f")


def _prepare_private_path(raw_path: Path) -> Path:
    expanded = raw_path.expanduser()
    if expanded.is_symlink() or expanded.parent.is_symlink():
        raise ValueError("API spend ledger path must not use a symlink")
    parent = expanded.parent.resolve()
    parent.mkdir(parents=True, exist_ok=True)
    parent.chmod(0o700)
    path = parent / expanded.name
    if path.exists():
        metadata = path.stat()
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError("API spend ledger must be a regular file")
        if hasattr(os, "getuid") and metadata.st_uid != os.getuid():
            raise PermissionError("API spend ledger must be owned by the current user")
    flags = os.O_RDWR | os.O_CREAT
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    os.close(fd)
    path.chmod(0o600)
    return path


def _existing_private_path(raw_path: Path) -> Path:
    expanded = raw_path.expanduser()
    if expanded.is_symlink() or expanded.parent.is_symlink():
        raise ValueError("API spend ledger path must not use a symlink")
    path = expanded.parent.resolve() / expanded.name
    metadata = path.stat()
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError("API spend ledger must be a regular file")
    if hasattr(os, "getuid") and metadata.st_uid != os.getuid():
        raise PermissionError("API spend ledger must be owned by the current user")
    return path


def _secure_sqlite_files(path: Path) -> None:
    for candidate in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
        if candidate.exists() and not candidate.is_symlink():
            try:
                candidate.chmod(0o600)
            except FileNotFoundError:
                pass
