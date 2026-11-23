"""Render-risk scoring and production SLO telemetry stay deterministic."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from config import Settings
from models import Platform, SourceMediaAnalysis, SourceVideoAsset
from services.render_telemetry import RenderTelemetryStore, assess_renderability


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        mock_mode=True,
        render_telemetry_path=tmp_path / "runs" / "render_telemetry.sqlite",
        render_telemetry_min_account_attempts=2,
        render_success_target=0.75,
        render_slo_minimum_attempts=5,
        render_p95_target_seconds=300,
        _env_file=None,
    )


def _source(*, account: str = "clean_source", analyzed: bool = True) -> SourceVideoAsset:
    analysis = None
    if analyzed:
        analysis = SourceMediaAnalysis(
            duration_seconds=36,
            width=1080,
            height=1920,
            fps=30,
            bitrate_bps=2_500_000,
            has_audio=True,
            mean_motion_score=12,
            peak_motion_score=30,
            recommended_start_time=0,
            recommended_end_time=36,
            technical_quality_score=92,
        )
    return SourceVideoAsset(
        platform=Platform.TIKTOK,
        origin_account=account,
        video_url="https://example.com/video.mp4",
        duration_seconds=36,
        view_count=100_000,
        comment_count=100,
        save_count=20,
        audio_id="audio-1",
        raw_transcript="Alcaraz and Sinner exchange shots in a rally",
        media_analysis=analysis,
    )


def test_renderability_scores_measured_risk_before_render(tmp_path: Path) -> None:
    settings = _settings(tmp_path).model_copy(
        update={"source_watermark_cleanup_accounts": {"risk_source"}}
    )

    clean = assess_renderability(_source(), settings=settings)
    risky = assess_renderability(
        _source(account="risk_source", analyzed=False), settings=settings
    )

    assert clean.score == 100
    assert clean.risk == "low"
    assert risky.score == 53
    assert risky.risk == "high"
    assert "media analysis unavailable" in " ".join(risky.reasons)


def test_render_outcomes_drive_bounded_account_ranking_and_slos(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    store = RenderTelemetryStore(settings)
    observed_at = datetime(2026, 9, 7, tzinfo=timezone.utc)
    assessment = assess_renderability(_source(), settings=settings)
    outcomes = [
        ("render-1", "stable", True, 100.0, {"render": 80.0, "watermark": 10.0}),
        ("render-2", "stable", True, 200.0, {"render": 160.0, "watermark": 20.0}),
        ("render-3", "fragile", False, 400.0, {"render": 390.0}),
        ("render-4", "fragile", False, 500.0, {"render": 490.0}),
    ]
    for render_id, account, success, elapsed, phase_timings in outcomes:
        assert store.record_outcome(
            render_id=render_id,
            thread_id=f"thread-{render_id}",
            source_platform=Platform.TIKTOK,
            source_key=f"tiktok:{render_id}",
            origin_account=account,
            destination_platform=Platform.YOUTUBE_SHORTS,
            success=success,
            failure_kind=None if success else "timeout",
            elapsed_seconds=elapsed,
            attempts=1,
            assessment=assessment,
            phase_timings=phase_timings,
            observed_at=observed_at,
        )
    assert not store.record_outcome(
        render_id="render-1",
        thread_id="duplicate",
        source_platform=Platform.TIKTOK,
        source_key="tiktok:duplicate",
        origin_account="stable",
        destination_platform=Platform.YOUTUBE_SHORTS,
        success=True,
        failure_kind=None,
        elapsed_seconds=1,
        attempts=1,
        assessment=assessment,
        observed_at=observed_at,
    )

    scores = store.account_reliability_scores(
        now=observed_at + timedelta(minutes=1)
    )
    summary = store.summary(now=observed_at + timedelta(minutes=1))

    assert scores == {"fragile": -10.0, "stable": 10.0}
    assert summary["attempts"] == 4
    assert summary["minimum_attempts"] == 5
    assert summary["status"] == "collecting"
    assert summary["renderer_invocations"] == 4
    assert summary["retries"] == 0
    assert summary["success_rate"] == 0.5
    assert summary["success_target_met"] is False
    assert summary["p95_seconds"] == 200.0
    assert summary["p95_target_met"] is True
    assert summary["phase_p95_seconds"] == {
        "render": 160.0,
        "watermark": 20.0,
    }
    assert summary["slowest_phase"] == "render"

    account_summaries = {
        item.account: item for item in store.account_summaries(now=observed_at)
    }
    assert account_summaries["stable"].attempts == 2
    assert account_summaries["stable"].success_rate == 1.0
    assert account_summaries["stable"].p95_seconds == 200.0


def test_render_slo_waits_for_its_evidence_floor_before_alerting(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    store = RenderTelemetryStore(settings)
    observed_at = datetime(2026, 9, 7, tzinfo=timezone.utc)
    assessment = assess_renderability(_source(), settings=settings)
    for index in range(5):
        store.record_outcome(
            render_id=f"render-{index}",
            thread_id=f"thread-{index}",
            source_platform=Platform.TIKTOK,
            source_key=f"tiktok:{index}",
            origin_account="fragile",
            destination_platform=Platform.YOUTUBE_SHORTS,
            success=index == 0,
            failure_kind=None if index == 0 else "timeout",
            elapsed_seconds=100 + index,
            attempts=1,
            assessment=assessment,
            observed_at=observed_at,
        )

    summary = store.summary(now=observed_at + timedelta(minutes=1))

    assert summary["status"] == "missed"
    assert summary["success_target_met"] is False
