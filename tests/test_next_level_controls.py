from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path

from config import Settings
from services.content_portfolio import build_portfolio_plan
from services.decision_replay import ReplayInputs, capture_snapshot, replay_snapshot
from services.original_analysis import load_and_validate_manifest
from services.original_analysis_workflow import (
    approve_private_canary,
    assemble_episode_manifest,
    canary_program_status,
    initialize_episode_workspace,
    private_canary_status,
    record_private_canary,
)
from services.route_profiles import (
    RouteProfile,
    audit_configuration,
    effective_route_profile,
)
from services.source_supply import build_source_supply_forecast


def test_original_analysis_kit_assembles_and_requires_human_canary_approval(
    tmp_path: Path,
) -> None:
    workspace = Path(
        initialize_episode_workspace(tmp_path, episode_id="week-one-analysis")[
            "workspace"
        ]
    )
    brief_path = workspace / "episode-brief.json"
    brief = json.loads(brief_path.read_text(encoding="utf-8"))
    brief["fact_check_references"] = ["ATP match report 2026-09-25"]
    brief_path.write_text(json.dumps(brief), encoding="utf-8")
    (workspace / "recordings" / "DROP-ONE-RECORDING-HERE.txt").unlink()
    (workspace / "recordings" / "operator.wav").write_bytes(b"RIFFoperator")

    manifest_path = assemble_episode_manifest(workspace)
    manifest, _ = load_and_validate_manifest(manifest_path)
    render = workspace / "render.mp4"
    render.write_bytes(b"render")
    record_private_canary(
        workspace,
        rendered_video=render,
        visibility="unlisted",
        platform_reference="youtube:private-id",
    )

    assert manifest.voice_kind == "operator_recorded"
    assert private_canary_status(workspace)["approved"] is False
    approve_private_canary(
        workspace,
        reviewed_by="operator",
        notes="Voice, facts, rights, and framing reviewed.",
    )
    assert private_canary_status(workspace)["approved"] is True
    progress = canary_program_status(tmp_path, target=10)
    assert progress["approved"] == 1
    assert progress["remaining"] == 9
    assert progress["next_action"] == "prepare_next_episode"


def test_portfolio_reserves_original_lane_and_never_requests_synthetic_voice() -> None:
    settings = Settings(weekly_digest_youtube_daily_target=1, _env_file=None)
    forecast = build_source_supply_forecast(
        settings,
        ready_items=1,
        healthy_sources=1,
        blocker=None,
        now=datetime(2026, 9, 25, tzinfo=timezone.utc),
    )

    plan = build_portfolio_plan(
        forecast,
        today=date(2026, 9, 25),
        original_published_this_week=False,
    )

    assert plan.original_analysis_slots == 1
    assert plan.next_lane == "original_analysis"
    assert plan.requires_operator_recording is True


def test_sanitized_decision_snapshot_replays_without_side_effects(tmp_path: Path) -> None:
    settings = Settings(_env_file=None)
    inputs = ReplayInputs(
        captured_at=datetime(2026, 9, 25, tzinfo=timezone.utc),
        ready_items=1,
        healthy_sources=2,
        blocker="discovery_already_used",
        discovery_total_runs=20,
        discovery_successful_runs=4,
        original_published_this_week=False,
    )
    path = tmp_path / "snapshot.json"

    capture_snapshot(path, inputs, settings)
    result = replay_snapshot(path, settings)

    assert result["matches"] is True
    assert result["side_effects"] == "disabled"
    assert "source_account" not in path.read_text(encoding="utf-8")


def test_route_profile_exposes_small_effective_policy() -> None:
    profile = RouteProfile(
        profile_name="production",
        route="tiktok_to_youtube",
        scheduler_runs_per_day=1,
        youtube_posts_per_day=1,
        original_analysis_per_week=1,
        candidate_queue_target_depth=2,
        allow_public_posts=False,
    )

    result = effective_route_profile(profile, Settings(_env_file=None))

    assert set(result["compiled_settings"]) == {
        "allow_public_posts",
        "candidate_queue_target_depth",
        "scheduler_runs_per_day",
        "weekly_digest_youtube_daily_target",
    }
    assert result["safety_gates"]["human_approval_required"] is True


def test_config_audit_scans_the_worktree_instead_of_skipping_it(tmp_path: Path) -> None:
    profile = RouteProfile(
        profile_name="production",
        route="tiktok_to_youtube",
        scheduler_runs_per_day=1,
        youtube_posts_per_day=1,
        original_analysis_per_week=1,
        candidate_queue_target_depth=2,
    )
    env = tmp_path / ".env"
    env.write_text("MOCK_MODE=true\n", encoding="utf-8")

    audit = audit_configuration(
        profile,
        settings=Settings(_env_file=None),
        env_path=env,
        project_root=Path(__file__).parents[1],
    )

    assert "mock_mode" not in audit["apparently_unused_settings"]
