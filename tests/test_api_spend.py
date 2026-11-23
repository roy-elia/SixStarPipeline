from __future__ import annotations

import multiprocessing
import os
import stat
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from config import Settings
from services import api_spend
from services.api_spend import (
    ApiBudgetExhausted,
    ApiSpendLedger,
    ApiSpendUnavailable,
    PromptTooLarge,
    SpendLimits,
    cost_from_usage,
    estimate_request,
    read_status,
)

NOW = datetime(2026, 10, 15, 12, 0, tzinfo=timezone.utc)
LIMITS = SpendLimits(
    monthly_usd=Decimal("90"), daily_usd=Decimal("5"), run_usd=Decimal("1.50")
)


class Clock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def _ledger(tmp_path: Path, limits: SpendLimits = LIMITS, clock: Clock | None = None):
    return ApiSpendLedger(tmp_path / "runs" / "api_spend.sqlite", limits, clock=clock or Clock())


def _estimate(cost: str, model: str = "claude-sonnet-5-5") -> api_spend.RequestEstimate:
    return api_spend.RequestEstimate(
        model=model, prompt_tokens=1, max_output_tokens=1, cost_usd=Decimal(cost)
    )


def test_pinned_prices_match_the_2026_10_10_table() -> None:
    assert api_spend.PRICING_RECORDED_ON.isoformat() == "2026-10-10"
    sonnet = api_spend.PRICING["claude-sonnet-5-5"]
    assert sonnet.standard == api_spend.TokenPrices(
        Decimal("2.00"), Decimal("10.00"), Decimal("2.50"), Decimal("4.00"), Decimal("0.10")
    )
    assert sonnet.long_context is None
    haiku = api_spend.PRICING["claude-haiku-5-5"]
    assert haiku.standard == api_spend.TokenPrices(
        Decimal("0.10"), Decimal("0.50"), Decimal("0.125"), Decimal("0.20"), Decimal("0.01")
    )
    assert haiku.long_context == api_spend.TokenPrices(
        Decimal("0.50"), Decimal("2.50"), Decimal("0.625"), Decimal("1.00"), Decimal("0.05")
    )
    assert haiku.long_context_threshold == 100_000
    assert haiku.max_prompt_tokens == 100_000
    opus = api_spend.PRICING["claude-opus-5-5"]
    assert opus.standard == api_spend.TokenPrices(
        Decimal("4.00"), Decimal("20.00"), Decimal("5.00"), Decimal("8.00"), Decimal("0.20")
    )
    assert opus.long_context is None
    assert set(api_spend.PRICING) == {"claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"}


def test_estimate_counts_utf8_bytes_and_image_ceiling() -> None:
    estimate = estimate_request(
        model="claude-haiku-5-5",
        texts=["abc", "é"],  # 3 + 2 bytes
        image_count=2,
        max_output_tokens=2000,
        cache_ttl=None,
    )
    assert estimate.prompt_tokens == 5 + 2 * 4784
    expected = (Decimal(9573) * Decimal("0.10") + Decimal(2000) * Decimal("0.50")) / 1_000_000
    assert estimate.cost_usd == expected.quantize(Decimal("0.000001"), rounding="ROUND_CEILING")


@pytest.mark.parametrize(
    ("ttl", "rate"),
    [(None, Decimal("2.00")), ("5m", Decimal("2.50")), ("1h", Decimal("4.00"))],
)
def test_estimate_prices_input_at_highest_cache_write_rate(ttl, rate) -> None:
    estimate = estimate_request(
        model="claude-sonnet-5-5",
        texts=["x" * 1000],
        image_count=0,
        max_output_tokens=8000,
        cache_ttl=ttl,
    )
    assert estimate.cost_usd == (Decimal(1000) * rate + Decimal(8000) * 10) / 1_000_000


def test_haiku_prompt_over_100k_tokens_is_refused() -> None:
    with pytest.raises(PromptTooLarge):
        estimate_request(
            model="claude-haiku-5-5",
            texts=["x" * 100_001],
            image_count=0,
            max_output_tokens=10,
            cache_ttl=None,
        )
    estimate_request(
        model="claude-haiku-5-5",
        texts=["x" * 100_000],
        image_count=0,
        max_output_tokens=10,
        cache_ttl=None,
    )


def test_unknown_model_fails_closed() -> None:
    with pytest.raises(ApiSpendUnavailable):
        estimate_request(
            model="claude-sonnet-5-6", texts=["x"], image_count=0, max_output_tokens=1, cache_ttl=None
        )
    with pytest.raises(ApiSpendUnavailable):
        cost_from_usage("gpt-4o", {"input_tokens": 1}, cache_ttl=None)


def test_unknown_model_is_refused_by_settings() -> None:
    with pytest.raises(ValueError):
        Settings(_env_file=None, anthropic_vision_model="claude-haiku-5")


def test_cost_from_usage_uses_every_usage_field() -> None:
    cost = cost_from_usage(
        "claude-sonnet-5-5",
        {
            "input_tokens": 1000,
            "output_tokens": 500,
            "cache_creation_input_tokens": 2000,
            "cache_read_input_tokens": 4000,
            "cache_creation": {
                "ephemeral_5m_input_tokens": 1500,
                "ephemeral_1h_input_tokens": 500,
            },
        },
        cache_ttl="5m",
    )
    expected = (
        Decimal(1000) * 2 + Decimal(500) * 10 + Decimal(1500) * Decimal("2.50")
        + Decimal(500) * 4 + Decimal(4000) * Decimal("0.10")
    ) / 1_000_000
    assert cost.cost_usd == expected
    assert (cost.input_tokens, cost.output_tokens) == (1000, 500)


def test_haiku_long_context_rate_applies_to_every_token() -> None:
    cost = cost_from_usage(
        "claude-haiku-5-5",
        {"input_tokens": 100_001, "output_tokens": 10},
        cache_ttl=None,
    )
    exact = (Decimal(100_001) * Decimal("0.50") + Decimal(10) * Decimal("2.50")) / 1_000_000
    # Costs round up to the micro-dollar so the ledger never understates spend.
    assert exact == Decimal("0.0500255")
    assert cost.cost_usd == Decimal("0.050026")


def test_ledger_file_is_private_and_refuses_symlinks(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    assert stat.S_IMODE(ledger.path.stat().st_mode) == 0o600
    target = tmp_path / "elsewhere.sqlite"
    target.write_bytes(b"")
    link = tmp_path / "runs" / "link.sqlite"
    link.symlink_to(target)
    with pytest.raises(ApiSpendUnavailable):
        ApiSpendLedger(link, LIMITS, clock=Clock())


def test_unreadable_ledger_blocks_the_call(tmp_path: Path) -> None:
    path = tmp_path / "runs" / "api_spend.sqlite"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"this is not a sqlite database at all" * 100)
    with pytest.raises(ApiSpendUnavailable):
        ApiSpendLedger(path, LIMITS, clock=Clock())


def test_run_daily_and_monthly_limits_are_hard_gates(tmp_path: Path) -> None:
    clock = Clock()
    ledger = _ledger(tmp_path, clock=clock)
    ledger.reserve(_estimate("1.00"), run_id="run-a")
    with pytest.raises(ApiBudgetExhausted) as run_limit:
        ledger.reserve(_estimate("0.60"), run_id="run-a")
    assert run_limit.value.scope == "run"
    for index in range(3):
        ledger.reserve(_estimate("1.30"), run_id=f"run-{index}")
    # 1.00 + 3 * 1.30 = 4.90 of the 5.00 day.
    with pytest.raises(ApiBudgetExhausted) as day_limit:
        ledger.reserve(_estimate("0.20"), run_id="run-z")
    assert day_limit.value.scope == "daily"

    # The next UTC day has a fresh daily allowance but the same month.
    clock.now = NOW.replace(hour=0) + timedelta(days=1)
    tight = ApiSpendLedger(
        ledger.path,
        SpendLimits(monthly_usd=Decimal("5.00"), daily_usd=Decimal("5"), run_usd=Decimal("1.50")),
        clock=clock,
    )
    with pytest.raises(ApiBudgetExhausted) as month_limit:
        tight.reserve(_estimate("0.20"), run_id="run-next-day")
    assert month_limit.value.scope == "monthly"


def test_months_and_days_are_utc(tmp_path: Path) -> None:
    # 23:30 on 31 October in Montreal is already November in UTC.
    clock = Clock(datetime(2026, 11, 1, 3, 30, tzinfo=timezone.utc))
    ledger = _ledger(tmp_path, clock=clock)
    ledger.reserve(_estimate("1.00"), run_id="r")
    status = ledger.status()
    assert status.month == "2026-11"
    clock.now = datetime(2026, 10, 31, 23, 0, tzinfo=timezone.utc)
    assert ledger.status().allocated_usd == 0


def test_settle_replaces_reservation_with_usage_cost(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    reservation = ledger.reserve(_estimate("0.50"), run_id="r")
    usage = cost_from_usage("claude-sonnet-5-5", {"input_tokens": 1000, "output_tokens": 100}, cache_ttl=None)
    settlement = ledger.settle(reservation, usage)
    assert settlement.amount_usd == Decimal("0.003")
    status = ledger.status()
    assert status.settled_usd == Decimal("0.003")
    assert status.reserved_usd == 0
    with pytest.raises(ValueError):
        ledger.settle(reservation, usage)


def test_unknown_outcome_settles_at_full_reservation(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    reservation = ledger.reserve(_estimate("0.50"), run_id="r")
    settlement = ledger.settle_unknown(reservation, "timeout")
    assert settlement.amount_usd == Decimal("0.50")
    assert ledger.status().spent_usd == Decimal("0.50")


def test_stale_reservations_count_as_spent(tmp_path: Path) -> None:
    clock = Clock()
    ledger = _ledger(tmp_path, clock=clock)
    ledger.reserve(_estimate("1.00"), run_id="crashed")
    clock.now = NOW + timedelta(hours=2)
    status = ledger.status()
    assert status.stale_usd == Decimal("1.00")
    assert status.spent_usd == Decimal("1.00")
    assert status.reserved_usd == 0
    # It still holds capacity: it is never released as free.
    assert status.today_usd == Decimal("1.00")
    with pytest.raises(ApiBudgetExhausted):
        ledger.reserve(_estimate("0.60"), run_id="crashed")


def test_thresholds_are_claimed_once_each(tmp_path: Path) -> None:
    limits = SpendLimits(monthly_usd=Decimal("10"), daily_usd=Decimal("10"), run_usd=Decimal("10"))
    ledger = _ledger(tmp_path, limits=limits)
    crossed: list[int] = []
    for amount in ("4.00", "1.50", "2.60", "1.50", "0.10"):
        reservation = ledger.reserve(_estimate(amount), run_id="r")
        crossed.extend(ledger.settle_unknown(reservation, "test").crossed_thresholds)
    assert crossed == [50, 80, 95]
    assert ledger.status().notified_thresholds == (50, 80, 95)


def test_status_projection_and_read_only_view(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        anthropic_spend_ledger_path=tmp_path / "runs" / "api_spend.sqlite",
    )
    assert read_status(settings) is None
    assert not (tmp_path / "runs" / "api_spend.sqlite").exists()
    clock = Clock(datetime(2026, 10, 11, 0, 0, tzinfo=timezone.utc))
    ledger = api_spend.ledger_from_settings(settings, clock=clock)
    ledger.settle_unknown(ledger.reserve(_estimate("1.00"), run_id="r"), "t")
    before = ledger.path.stat().st_mtime_ns
    status = read_status(settings, clock=clock)
    assert status is not None
    # $1 over 10 elapsed days of a 31-day month.
    assert status.projected_month_end_usd == Decimal("3.10")
    assert status.as_dict()["remaining_usd"] == "89.0000"
    assert ledger.path.stat().st_mtime_ns == before


def _reserve_worker(path: str, results) -> None:
    ledger = ApiSpendLedger(
        path,
        SpendLimits(monthly_usd=Decimal("90"), daily_usd=Decimal("1.00"), run_usd=Decimal("1.00")),
        clock=lambda: NOW,
    )
    try:
        ledger.reserve(_estimate("0.30"), run_id=f"worker-{os.getpid()}")
        results.put("ok")
    except ApiBudgetExhausted:
        results.put("refused")


def test_concurrent_workers_cannot_overspend(tmp_path: Path) -> None:
    path = tmp_path / "runs" / "api_spend.sqlite"
    _ledger(tmp_path)
    context = multiprocessing.get_context("spawn")
    results = context.Queue()
    workers = [
        context.Process(target=_reserve_worker, args=(str(path), results)) for _ in range(8)
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(60)
    outcomes = sorted(results.get(timeout=5) for _ in workers)
    # Only three $0.30 reservations fit in a $1.00 day.
    assert outcomes.count("ok") == 3
    assert outcomes.count("refused") == 5
