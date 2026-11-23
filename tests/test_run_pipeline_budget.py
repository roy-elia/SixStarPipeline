"""Tests for run_pipeline budget reservation honesty + OAuth bootstrap wiring.

Covers the review fixes: the generic scraper provider fans out one request per
target, so the daily USD/run ceiling must reserve per target (not a flat 1);
the Apify provider batches into one charge-capped run; the child cannot be told
to skip the budget by an environment boolean; and mock OAuth bootstrap is safe.
"""

from __future__ import annotations

from decimal import Decimal

import run_pipeline
from config import Settings


def _live_scraper_settings(tmp_path, **overrides) -> Settings:
    base = dict(
        mock_mode=True,          # other services stay mocked
        mock_scraper=False,      # scraper live -> budget applies
        run_budget_enabled=True,
        run_budget_path=tmp_path / "budget.sqlite",
        apify_max_total_charge_usd=0.05,
        _env_file=None,
    )
    base.update(overrides)
    return Settings(**base)


def test_generic_provider_reserves_per_target(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("RUN_BUDGET_PARENT_RESERVED", raising=False)
    settings = _live_scraper_settings(tmp_path, scraper_provider="generic")

    budget, reservation = run_pipeline._acquire_run_budget(
        settings,
        ["a", "b", "c"],
        source_platform=run_pipeline.Platform.TIKTOK,
    )

    assert budget is not None and reservation is not None
    allocated = budget.usage().allocated
    assert allocated.scraper_runs == 3
    # 0.05 * 3 == 0.15, allowing for float->Decimal coercion.
    assert Decimal("0.149") < allocated.scraper_usd < Decimal("0.151")


def test_apify_provider_reserves_single_batched_run(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("RUN_BUDGET_PARENT_RESERVED", raising=False)
    settings = _live_scraper_settings(tmp_path, scraper_provider="apify")

    budget, reservation = run_pipeline._acquire_run_budget(
        settings,
        ["a", "b", "c"],
        source_platform=run_pipeline.Platform.TIKTOK,
    )

    assert reservation is not None
    assert budget.usage().allocated.scraper_runs == 1


def test_mock_scraper_skips_budget(tmp_path) -> None:
    settings = Settings(
        mock_mode=True, run_budget_path=tmp_path / "b.sqlite", _env_file=None
    )
    assert run_pipeline._acquire_run_budget(
        settings,
        ["a"],
        source_platform=run_pipeline.Platform.YOUTUBE_SHORTS,
    ) == (None, None)


def test_parent_reserved_boolean_cannot_bypass_child_budget(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("RUN_BUDGET_PARENT_RESERVED", "1")
    settings = _live_scraper_settings(tmp_path, scraper_provider="generic")

    budget, reservation = run_pipeline._acquire_run_budget(
        settings,
        ["a"],
        source_platform=run_pipeline.Platform.TIKTOK,
    )

    assert budget is not None and reservation is not None
    assert budget.usage().reserved.scraper_runs == 1


def test_required_budget_uses_dotenv_provider_and_target_fanout(tmp_path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "MOCK_MODE=true",
                "MOCK_SCRAPER=false",
                "SCRAPER_PROVIDER=generic",
                "APIFY_MAX_TOTAL_CHARGE_USD=0.07",
            ]
        ),
        encoding="utf-8",
    )
    settings = Settings(_env_file=env_file)

    amounts = run_pipeline._required_budget_amounts(
        settings,
        ["a", "b", "c"],
        source_platform=run_pipeline.Platform.TIKTOK,
    )

    assert amounts.scraper_runs == 3
    assert amounts.scraper_usd == Decimal("0.210000")


def test_local_youtube_discovery_reserves_no_scraper_usd(tmp_path) -> None:
    settings = _live_scraper_settings(tmp_path, scraper_provider="apify")

    amounts = run_pipeline._required_budget_amounts(
        settings,
        ["example_creator_b", "example_creator_d"],
        source_platform=run_pipeline.Platform.YOUTUBE_SHORTS,
    )

    assert amounts.scraper_runs == 1
    assert amounts.scraper_usd == Decimal("0")


def test_local_tiktok_discovery_reserves_no_scraper_usd(tmp_path) -> None:
    settings = _live_scraper_settings(
        tmp_path,
        scraper_provider="apify",
        tiktok_discovery_provider="yt_dlp",
    )

    amounts = run_pipeline._required_budget_amounts(
        settings,
        ["example_creator_e"],
        source_platform=run_pipeline.Platform.TIKTOK,
    )

    assert amounts.scraper_runs == 1
    assert amounts.scraper_usd == Decimal("0")


def test_actual_budget_releases_render_when_graph_did_not_render() -> None:
    reserved = run_pipeline.BudgetAmounts(scraper_runs=1, renders=1)

    actual = run_pipeline._actual_budget_amounts(
        reserved,
        {"render_output": None},
    )

    assert actual == run_pipeline.BudgetAmounts(scraper_runs=1, renders=0)


def test_actual_budget_keeps_render_when_graph_produced_asset() -> None:
    reserved = run_pipeline.BudgetAmounts(scraper_runs=1, renders=1)

    actual = run_pipeline._actual_budget_amounts(
        reserved,
        # "Produced an asset" is the output_path, not the presence of the dict:
        # a failed render emits the same dict with output_path None.
        {"render_output": {"render_id": "render-1", "output_path": "/tmp/a.mp4"}},
    )

    assert actual == reserved


def test_actual_budget_refunds_a_render_that_produced_no_file() -> None:
    """A render that failed emits render_output with output_path None."""

    reserved = run_pipeline.BudgetAmounts(scraper_runs=1, renders=1)

    actual = run_pipeline._actual_budget_amounts(
        reserved,
        {"render_output": {"render_id": "render-1", "output_path": None}},
    )

    assert actual.renders == 0


def test_explicit_youtube_apify_fallback_reserves_charge_cap(tmp_path) -> None:
    settings = _live_scraper_settings(
        tmp_path,
        scraper_provider="apify",
        youtube_apify_fallback_enabled=True,
    )

    amounts = run_pipeline._required_budget_amounts(
        settings,
        ["example_creator_b", "example_creator_d"],
        source_platform=run_pipeline.Platform.YOUTUBE_SHORTS,
    )

    assert amounts.scraper_runs == 1
    assert amounts.scraper_usd == Decimal("0.050000")


def test_bootstrap_oauth_token_store_noops_in_mock(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        run_pipeline,
        "get_settings",
        lambda: Settings(mock_mode=True, _env_file=None),
    )
    # Must not raise and must not touch any token store in mock mode.
    run_pipeline._bootstrap_oauth_token_store()


def test_actual_budget_releases_render_when_the_graph_never_returned() -> None:
    # A crashed or terminated run rendered nothing, so it owes no render.

    reserved = run_pipeline.BudgetAmounts(scraper_runs=1, renders=1)

    actual = run_pipeline._actual_budget_amounts(reserved, {})

    assert actual.renders == 0
