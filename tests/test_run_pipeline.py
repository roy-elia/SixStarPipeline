"""Hermetic tests for the pipeline runner's termination and settlement paths."""

from __future__ import annotations

import json
import os
import signal
import time
from decimal import Decimal

import pytest

import run_pipeline
from config import Settings
from models import Platform
from services.audit import AuditService
from services.candidate_queue import CandidateQueue
from services.run_budget import BudgetAmounts


def test_sigterm_handler_routes_through_the_budget_commit() -> None:
    # A scheduler stop must unwind through main's ``finally`` so the reservation
    # is settled instead of leaking a render slot for the rest of the day.
    with pytest.raises(KeyboardInterrupt):
        run_pipeline._raise_keyboard_interrupt(signal.SIGTERM, None)


def _apify_tiktok_settings() -> Settings:
    """A route where discovery is one charge-capped Apify Actor run per pass."""

    return Settings(
        mock_mode=True,
        mock_scraper=False,
        scraper_provider="apify",
        tiktok_discovery_provider="configured",
        apify_max_total_charge_usd=0.5,
        _env_file=None,
    )


def test_backup_tier_reserves_a_second_discovery_pass_on_an_apify_route() -> None:
    """scout_node calls fetch_recent_profiles a second time for the backup tier,
    and ScraperService starts one charge-capped Actor run per call.

    The local/Apify branch pins the count at one request per pass whatever the
    account list length, so appending backup names to the primary list changed
    the reservation by nothing and the daily scraper ceilings stopped being real
    ceilings.
    """

    settings = _apify_tiktok_settings()

    primary_only = run_pipeline._required_budget_amounts(
        settings,
        ["example_creator_b"],
        source_platform=Platform.TIKTOK,
    )
    with_backups = run_pipeline._required_budget_amounts(
        settings,
        ["example_creator_b"],
        source_platform=Platform.TIKTOK,
        backup_targets=["example_creator_d", "example_creator_e", "example_creator_l"],
    )

    assert primary_only.scraper_runs == 1
    assert with_backups.scraper_runs == 2
    assert primary_only.scraper_usd == Decimal("0.5")
    assert with_backups.scraper_usd == Decimal("1.0")
    # Renders and publish attempts are per-cycle, not per-pass.
    assert with_backups.renders == primary_only.renders
    assert with_backups.publish_attempts == primary_only.publish_attempts


def test_empty_backup_tier_leaves_the_reservation_untouched() -> None:
    settings = _apify_tiktok_settings()

    baseline = run_pipeline._required_budget_amounts(
        settings,
        ["example_creator_b"],
        source_platform=Platform.TIKTOK,
    )
    explicit_empty = run_pipeline._required_budget_amounts(
        settings,
        ["example_creator_b"],
        source_platform=Platform.TIKTOK,
        backup_targets=[],
    )

    assert explicit_empty == baseline
    assert explicit_empty.scraper_runs == 1


def test_generic_provider_still_reserves_one_request_per_account_per_tier() -> None:
    """The per-account branch must keep counting accounts, in both tiers."""

    settings = Settings(
        mock_mode=True,
        mock_scraper=False,
        scraper_provider="generic",
        tiktok_discovery_provider="configured",
        _env_file=None,
    )

    amounts = run_pipeline._required_budget_amounts(
        settings,
        ["a", "b", "c"],
        source_platform=Platform.TIKTOK,
        backup_targets=["d", "e"],
    )

    assert amounts.scraper_runs == 5


def test_unused_backup_pass_is_refunded_at_settlement() -> None:
    """An unused second pass must not commit the second Actor run."""

    settings = _apify_tiktok_settings()
    reserved = run_pipeline._required_budget_amounts(
        settings,
        ["example_creator_b"],
        source_platform=Platform.TIKTOK,
        backup_targets=["example_creator_d"],
    )
    backup_amounts = run_pipeline._backup_pass_budget_amounts(
        settings,
        source_platform=Platform.TIKTOK,
        backup_targets=["example_creator_d"],
    )

    not_reached = run_pipeline._actual_budget_amounts(
        reserved,
        {"paid_scrape_started": True, "backup_scrape_started": False},
        backup_amounts=backup_amounts,
    )
    reached = run_pipeline._actual_budget_amounts(
        reserved,
        {"paid_scrape_started": True, "backup_scrape_started": True},
        backup_amounts=backup_amounts,
    )
    # Silence from the graph commits the worst case, same rule as the primary
    # pass: only an explicit "it did not run" releases the reservation.
    silent = run_pipeline._actual_budget_amounts(
        reserved,
        {"paid_scrape_started": True},
        backup_amounts=backup_amounts,
    )

    assert reserved.scraper_runs == 2
    assert (not_reached.scraper_runs, not_reached.scraper_usd) == (1, Decimal("0.5"))
    assert (reached.scraper_runs, reached.scraper_usd) == (2, Decimal("1.0"))
    assert (silent.scraper_runs, silent.scraper_usd) == (2, Decimal("1.0"))


def test_a_failed_render_is_not_charged_against_the_daily_ceiling() -> None:
    """2026-08-17: three failed renders committed a render each, and the day's
    ceiling of ten filled up with nothing published. Both agents then skipped
    every remaining cycle with budget_exhausted, so a bad morning closed the day.

    The graph sets render_output on failure too - a dict whose output_path is
    None - so testing the object's presence charges for a render nobody got.
    """

    reserved = BudgetAmounts(
        scraper_usd=Decimal("0"), scraper_runs=0, renders=1, publish_attempts=1
    )

    actual = run_pipeline._actual_budget_amounts(
        reserved,
        {
            "paid_scrape_started": False,
            "render_output": {"render_id": "remotion-x", "output_path": None},
        },
    )

    assert actual.renders == 0


def test_a_successful_render_is_still_charged() -> None:
    reserved = BudgetAmounts(
        scraper_usd=Decimal("0"), scraper_runs=0, renders=1, publish_attempts=1
    )

    actual = run_pipeline._actual_budget_amounts(
        reserved,
        {
            "paid_scrape_started": False,
            "render_output": {
                "render_id": "remotion-x",
                "output_path": "/tmp/out.mp4",
            },
        },
    )

    assert actual.renders == 1


def test_no_paid_request_still_refunds_both_reserved_passes() -> None:
    settings = _apify_tiktok_settings()
    reserved = run_pipeline._required_budget_amounts(
        settings,
        ["example_creator_b"],
        source_platform=Platform.TIKTOK,
        backup_targets=["example_creator_d"],
    )

    actual = run_pipeline._actual_budget_amounts(
        reserved,
        {"paid_scrape_started": False, "backup_scrape_started": False},
        backup_amounts=run_pipeline._backup_pass_budget_amounts(
            settings,
            source_platform=Platform.TIKTOK,
            backup_targets=["example_creator_d"],
        ),
    )

    assert actual.scraper_runs == 0
    assert actual.scraper_usd == Decimal("0")


def test_actual_budget_releases_scraper_spend_when_no_paid_request_ran() -> None:
    reserved = run_pipeline.BudgetAmounts(
        scraper_usd=Decimal("0.50"),
        scraper_runs=1,
        renders=1,
    )

    actual = run_pipeline._actual_budget_amounts(
        reserved,
        {
            "paid_scrape_started": False,
            # Carries an output_path, because the subject here is the released
            # scraper spend and the render is meant to have succeeded. The graph
            # always emits this key; only a failed render leaves it None.
            "render_output": {
                "render_id": "render-1",
                "output_path": "/tmp/render-1.mp4",
            },
        },
    )

    assert actual == run_pipeline.BudgetAmounts(
        scraper_usd=Decimal("0"),
        scraper_runs=0,
        renders=1,
    )


def test_actual_budget_commits_scraper_spend_when_the_graph_is_silent() -> None:
    reserved = run_pipeline.BudgetAmounts(
        scraper_usd=Decimal("0.50"),
        scraper_runs=1,
        renders=1,
    )

    unknown = run_pipeline._actual_budget_amounts(reserved, {"render_output": None})
    started = run_pipeline._actual_budget_amounts(
        reserved,
        {"paid_scrape_started": True, "render_output": None},
    )

    assert unknown.scraper_usd == Decimal("0.50")
    assert unknown.scraper_runs == 1
    assert started.scraper_usd == Decimal("0.50")


def test_startup_maintenance_reclaims_render_bytes_and_rotates_logs(tmp_path) -> None:
    runs_dir = tmp_path / "runs"
    render_dir = tmp_path / "renders"
    runs_dir.mkdir()
    settings = Settings(
        mock_mode=True,
        audit_runs_dir=runs_dir,
        candidate_queue_path=runs_dir / "candidate_queue.sqlite",
        render_output_dir=render_dir,
        render_output_retention_days=3,
        audit_max_file_bytes=64 * 1024,
        _env_file=None,
    )
    abandoned = render_dir / "old-thread" / "remotion-abandoned"
    abandoned.mkdir(parents=True)
    (abandoned / "remotion-abandoned.mp4").write_bytes(b"video")
    expired = time.time() - 30 * 86_400
    os.utime(abandoned, (expired, expired))
    oversized = runs_dir / "com.alcarazattack.pipeline.stderr.log"
    oversized.write_bytes(b"e" * (70 * 1024))

    maintenance = run_pipeline._startup_maintenance(
        AuditService(settings=settings, runs_dir=runs_dir),
        settings,
        runs_dir=runs_dir,
    )

    assert maintenance["expired_render_directories"] == 1
    assert maintenance["rotated_worker_logs"] == 1
    assert maintenance["expired_run_directories"] == 0
    assert maintenance["render_output_free_bytes"] > 0
    assert not abandoned.exists()
    assert oversized.stat().st_size == 0


def test_startup_maintenance_keeps_queued_candidate_audit_state(tmp_path) -> None:
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    settings = Settings(
        mock_mode=True,
        candidate_queue_enabled=True,
        scheduler_posting_window_enabled=True,
        candidate_queue_path=runs_dir / "candidate_queue.sqlite",
        audit_runs_dir=runs_dir,
        audit_stale_run_grace_seconds=300,
        render_output_dir=tmp_path / "renders",
        _env_file=None,
    )
    audit = AuditService(settings=settings, runs_dir=runs_dir)
    audit.record_event(
        thread_id="queued-thread",
        event_type="approved_candidate_queued",
        stage="awaiting_approval",
        state={"current_stage": "awaiting_approval", "logs": []},
    )
    run_dir = audit.runs_dir / "queued-thread"
    os.utime(run_dir / "latest_state.json", (1_000.0, 1_000.0))
    os.utime(run_dir / "events.jsonl", (1_000.0, 1_000.0))
    CandidateQueue(settings, runs_dir=runs_dir).enqueue(
        thread_id="queued-thread",
        source_platform=Platform.TIKTOK,
        source_key="tiktok:queued-source",
        destination_platform=Platform.YOUTUBE_SHORTS,
        render_id="render-queued",
        content_sha256="a" * 64,
        approval_sha256="b" * 64,
        checkpoint_db=tmp_path / "checkpoints.sqlite",
        runs_dir=runs_dir,
        review_message_id=101,
    )

    maintenance = run_pipeline._startup_maintenance(
        audit,
        settings,
        runs_dir=runs_dir,
    )

    latest = json.loads((run_dir / "latest_state.json").read_text(encoding="utf-8"))
    assert maintenance["stale_runs_reconciled"] == 0
    assert maintenance["stale_reviews_reconciled"] == 0
    assert latest["current_stage"] == "awaiting_approval"


def test_the_tiktok_handle_resolves_to_its_youtube_channel() -> None:
    """The plists name accounts in TikTok terms; YouTube uses different handles.

    Both LaunchAgents pass example_creator_a, which is the creator's TikTok handle.
    On YouTube that 404s - the channel is example_creator_b - so half the primary tier
    of the TikTok-publishing route was fetching nothing at all.
    """

    resolved = run_pipeline._canonical_profile_names(
        ["example_creator_a", "example_creator_c"],
        source_platform=Platform.YOUTUBE_SHORTS,
    )

    assert resolved == ["example_creator_b", "example_creator_c"]


def test_the_tiktok_route_keeps_the_tiktok_handles() -> None:
    """The alias is a YouTube fact and must not touch TikTok discovery."""

    resolved = run_pipeline._canonical_profile_names(
        ["example_creator_a", "example_creator_c"],
        source_platform=Platform.TIKTOK,
    )

    assert resolved == ["example_creator_a", "example_creator_c"]


def test_startup_maintenance_never_resolves_the_real_temp_directories(
    tmp_path, monkeypatch
) -> None:
    """Only the outermost entry point may name a directory on the real machine.

    This hazard moved up a level twice before it was fixed here. While an inner
    function resolved the temp roots itself, any test calling that function swept
    the real /tmp - and running the suite deleted render frames off the developer's
    own machine. The roots are resolved once, in main(), and passed down; every
    layer below takes them as an argument, so a test that does not ask for a
    sweep cannot cause one.
    """

    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    settings = Settings(
        mock_mode=True,
        audit_runs_dir=runs_dir,
        candidate_queue_path=runs_dir / "candidate_queue.sqlite",
        render_output_dir=tmp_path / "renders",
        _env_file=None,
    )

    def _forbidden() -> list:
        raise AssertionError("startup maintenance resolved the machine's temp dirs")

    monkeypatch.setattr(run_pipeline, "render_scratch_roots", _forbidden)

    maintenance = run_pipeline._startup_maintenance(
        AuditService(settings=settings, runs_dir=runs_dir),
        settings,
        runs_dir=runs_dir,
    )

    assert maintenance["orphaned_render_scratch"] == 0


def test_terminal_failure_classifies_watermark_removal() -> None:
    failure = run_pipeline._terminal_failure(
        {
            "current_stage": "failed",
            "render_output": {
                "error_message": "clean-plate could not repair the watermark",
                "source_mark_unrepairable": True,
            },
        },
        exit_code=run_pipeline.EXIT_PIPELINE_ERROR,
    )

    assert failure == {
        "category": "watermark_removal",
        "summary": "clean-plate could not repair the watermark",
    }


def test_terminal_failure_classifies_preflight_and_redacts_secrets() -> None:
    failure = run_pipeline._terminal_failure(
        {
            "current_stage": "failed",
            "logs": [
                "Preflight failed: required model while calling Bearer secret-token"
            ],
        },
        exit_code=run_pipeline.EXIT_PIPELINE_ERROR,
    )

    assert failure is not None
    assert failure["category"] == "preflight"
    assert "secret-token" not in failure["summary"]


def test_failure_handoff_carries_thread_route_and_category(tmp_path) -> None:
    result = {
        "current_stage": "failed",
        "render_output": {
            "error_message": "source watermark timing analysis timed out",
            "source_mark_unrepairable": False,
        },
        "logs": ["Render failed after 2 attempts."],
    }

    run_pipeline._record_discovery_reasons(
        tmp_path,
        run_pipeline.EXIT_PIPELINE_ERROR,
        result,
        thread_id="thread-one",
        route="tiktok_to_youtube",
    )

    payload = json.loads(
        (tmp_path / run_pipeline.DISCOVERY_REASONS_FILENAME).read_text(
            encoding="utf-8"
        )
    )
    assert payload["thread_id"] == "thread-one"
    assert payload["route"] == "tiktok_to_youtube"
    assert payload["category"] == "watermark_removal"


def test_failure_handoff_sanitizes_every_reason(tmp_path) -> None:
    result = {
        "current_stage": "failed",
        "logs": ["Pipeline failed while calling Bearer secret-token"],
    }

    run_pipeline._record_discovery_reasons(
        tmp_path,
        run_pipeline.EXIT_PIPELINE_ERROR,
        result,
        thread_id="thread-one",
        route="tiktok_to_youtube",
    )

    payload = json.loads(
        (tmp_path / run_pipeline.DISCOVERY_REASONS_FILENAME).read_text(
            encoding="utf-8"
        )
    )
    assert "secret-token" not in json.dumps(payload)
