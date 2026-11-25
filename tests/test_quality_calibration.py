"""Hermetic tests for the quality-gate benchmark and calibration harness."""

from __future__ import annotations

import json
import stat

import pytest

from config import Settings
from models import SourceMediaAnalysis, SourceVideoAsset
from review_quality import main
from services.quality_benchmark import ReviewDecision
from services.quality_calibration import (
    ThresholdRecommendation,
    evaluate_source_gate,
    load_benchmark_cases,
    recommend_min_quality_score,
    save_benchmark_case,
)


def _analysis(technical_score: float) -> SourceMediaAnalysis:
    return SourceMediaAnalysis(
        duration_seconds=36,
        width=1080,
        height=1920,
        fps=30,
        bitrate_bps=5_000_000,
        has_audio=True,
        mean_audio_db=-18,
        mean_motion_score=8,
        peak_motion_score=20,
        scene_change_count=2,
        black_frame_ratio=0,
        recommended_start_time=0,
        recommended_end_time=36,
        technical_quality_score=technical_score,
    )


def _asset(index: int, *, technical_score: float, url: str | None = None) -> SourceVideoAsset:
    return SourceVideoAsset(
        platform="tiktok",
        origin_account="review_account",
        video_url=url or f"https://cdn.example/v{index}",
        source_id=f"vid-{index}",
        view_count=50_000,
        comment_count=10,
        save_count=5,
        like_count=100,
        audio_id="audio",
        raw_transcript="alcaraz match point winner forehand rally",
        duration_seconds=36,
        source_width=1080,
        source_height=1920,
        media_analysis=_analysis(technical_score),
        published_at=None,
    )


def _permissive_settings() -> Settings:
    return Settings(
        mock_mode=True,
        source_analysis_min_score=55,
        source_vision_required=False,
        min_source_action_score=0,
        min_source_view_count=0,
        min_source_weighted_engagement_rate=0,
        reject_preedited_source_formats=False,
        source_require_gta6_mention=False,
        _env_file=None,
    )


def _seed(directory, *, approved: int, rejected: int) -> None:
    for index in range(approved):
        save_benchmark_case(
            directory,
            asset=_asset(index, technical_score=95),
            label=ReviewDecision.APPROVED,
            note="clean vertical point",
        )
    for index in range(rejected):
        save_benchmark_case(
            directory,
            asset=_asset(1000 + index, technical_score=10),
            label=ReviewDecision.REJECTED,
            note="soft footage",
        )


def test_save_sanitizes_secrets_and_sets_private_permissions(tmp_path) -> None:
    directory = tmp_path / "cases"
    token = "sk-proj-abcdefghijklmnopqrstuvwxyz123456"
    destination = save_benchmark_case(
        directory,
        asset=_asset(
            1,
            technical_score=95,
            url=f"https://user:{token}@cdn.example/v1?api_key={token}",
        ),
        label=ReviewDecision.APPROVED,
    )

    text = destination.read_text(encoding="utf-8")
    assert token not in text
    payload = json.loads(text)
    assert payload["asset"]["video_url"] == "https://cdn.example/v1"
    assert stat.S_IMODE(destination.stat().st_mode) == 0o600
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700

    cases = load_benchmark_cases(directory)
    assert len(cases) == 1
    assert cases[0].label is ReviewDecision.APPROVED


def test_load_rejects_symlinked_case_file(tmp_path) -> None:
    directory = tmp_path / "cases"
    save_benchmark_case(
        directory, asset=_asset(1, technical_score=95), label=ReviewDecision.APPROVED
    )
    target = tmp_path / "outside.json"
    target.write_text("{}", encoding="utf-8")
    (directory / "evil.json").symlink_to(target)

    with pytest.raises(ValueError, match="regular file"):
        load_benchmark_cases(directory)


def test_evaluate_reports_precision_recall_and_error_cases(tmp_path) -> None:
    directory = tmp_path / "cases"
    _seed(directory, approved=5, rejected=5)
    # One approved case that the score gate will wrongly reject (false reject).
    save_benchmark_case(
        directory,
        asset=_asset(50, technical_score=10),
        label=ReviewDecision.APPROVED,
        note="great point but soft camera",
    )
    # One rejected case the gate will wrongly accept (false accept).
    save_benchmark_case(
        directory,
        asset=_asset(60, technical_score=95),
        label=ReviewDecision.REJECTED,
        note="sharp but boring warm-up",
    )
    cases = load_benchmark_cases(directory)

    report = evaluate_source_gate(cases, settings=_permissive_settings())

    assert report.total == 12
    assert report.true_positives == 5
    assert report.false_negatives == 1
    assert report.false_positives == 1
    assert report.true_negatives == 5
    assert report.precision == pytest.approx(5 / 6, rel=1e-3)
    assert report.recall == pytest.approx(5 / 6, rel=1e-3)
    assert len(report.false_accepts) == 1
    assert len(report.false_rejects) == 1
    assert report.false_rejects[0].reason is not None


def test_recommend_min_quality_score_finds_separating_threshold(tmp_path) -> None:
    directory = tmp_path / "cases"
    _seed(directory, approved=12, rejected=12)
    cases = load_benchmark_cases(directory)

    recommendation = recommend_min_quality_score(cases, min_samples=10)

    assert recommendation.meets_target is True
    assert recommendation.setting == "source_analysis_min_score"
    assert 10 < (recommendation.recommended_threshold or 0) <= 95
    assert recommendation.achieved_precision == 1.0
    assert recommendation.achieved_recall == 1.0


def test_recommend_requires_minimum_support(tmp_path) -> None:
    directory = tmp_path / "cases"
    _seed(directory, approved=2, rejected=2)
    cases = load_benchmark_cases(directory)

    recommendation = recommend_min_quality_score(cases, min_samples=20)

    assert isinstance(recommendation, ThresholdRecommendation)
    assert recommendation.recommended_threshold is None
    assert recommendation.meets_target is False
    assert "insufficient" in recommendation.reason


def test_recommend_flags_inseparable_labels(tmp_path) -> None:
    directory = tmp_path / "cases"
    # Identical feature values under both labels cannot separate.
    for index in range(6):
        save_benchmark_case(
            directory,
            asset=_asset(index, technical_score=70),
            label=ReviewDecision.APPROVED,
        )
    for index in range(6):
        save_benchmark_case(
            directory,
            asset=_asset(1000 + index, technical_score=70),
            label=ReviewDecision.REJECTED,
        )
    cases = load_benchmark_cases(directory)

    recommendation = recommend_min_quality_score(cases, min_samples=4)

    assert recommendation.meets_target is False
    assert recommendation.achieved_precision is not None
    assert recommendation.achieved_precision < 1.0


def test_cli_bench_add_list_and_calibrate(tmp_path, capsys) -> None:
    cases_dir = tmp_path / "cases"
    asset_file = tmp_path / "asset.json"
    asset_file.write_text(
        _asset(1, technical_score=95).model_dump_json(), encoding="utf-8"
    )

    assert (
        main(
            [
                "--cases-dir",
                str(cases_dir),
                "bench-add",
                "--asset-json",
                str(asset_file),
                "--label",
                "approved",
                "--note",
                "clean point",
            ]
        )
        == 0
    )
    added = json.loads(capsys.readouterr().out)
    assert added["label"] == "approved"

    assert main(["--cases-dir", str(cases_dir), "bench-list"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed[0]["platform"] == "tiktok"
    assert "vid-1" not in json.dumps(listed)

    assert (
        main(
            [
                "--cases-dir",
                str(cases_dir),
                "bench-calibrate",
                "--min-samples",
                "1",
            ]
        )
        == 0
    )
    summary = json.loads(capsys.readouterr().out)
    assert summary["total_cases"] == 1
    assert any(
        item["setting"] == "source_analysis_min_score"
        for item in summary["recommendations"]
    )
