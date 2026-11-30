"""Tests for the private source-analysis TTL cache."""

from __future__ import annotations

import stat

import pytest

from config import Settings
from models import Platform, SourceMediaAnalysis, SourceVideoAsset
from services.media_analysis_cache import (
    SourceMediaAnalysisCache,
    SourceRejectionCache,
)


def _settings(tmp_path, **overrides: object) -> Settings:
    payload: dict[str, object] = {
        "mock_mode": True,
        "source_analysis_cache_dir": tmp_path / "analysis-cache",
        "source_analysis_cache_ttl_seconds": 3_600,
        "_env_file": None,
    }
    payload.update(overrides)
    return Settings(**payload)


def _source() -> SourceVideoAsset:
    return SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account="example_creator_d",
        video_url="https://www.youtube.com/shorts/cache123",
        source_id="cache123",
        view_count=500_000,
        comment_count=1_000,
        save_count=2_000,
        audio_id="audio-cache",
        raw_transcript="Sinner finishes a long rally.",
    )


def _analysis() -> SourceMediaAnalysis:
    return SourceMediaAnalysis(
        duration_seconds=36,
        width=1080,
        height=1920,
        fps=30,
        bitrate_bps=4_000_000,
        has_audio=True,
        mean_audio_db=-14,
        mean_motion_score=10,
        peak_motion_score=30,
        scene_change_count=1,
        recommended_start_time=2,
        recommended_end_time=34,
        technical_quality_score=90,
    )


def test_analysis_cache_reuses_identical_media_and_settings(tmp_path) -> None:
    settings = _settings(tmp_path)
    cache = SourceMediaAnalysisCache(settings)
    media_path = tmp_path / "source.mp4"
    media_path.write_bytes(b"stable-media")

    cache.store(_source(), media_path, _analysis())
    loaded = cache.load(_source(), media_path)

    assert loaded == _analysis()
    cache_files = list(settings.source_analysis_cache_dir.glob("*.json"))
    assert len(cache_files) == 1
    assert stat.S_IMODE(cache_files[0].stat().st_mode) == 0o600
    assert stat.S_IMODE(cache_files[0].parent.stat().st_mode) == 0o700


def test_analysis_cache_rejects_changed_media_bytes(tmp_path) -> None:
    settings = _settings(tmp_path)
    cache = SourceMediaAnalysisCache(settings)
    media_path = tmp_path / "source.mp4"
    media_path.write_bytes(b"first-version")
    cache.store(_source(), media_path, _analysis())

    media_path.write_bytes(b"changed-version")

    assert cache.load(_source(), media_path) is None


def test_analysis_cache_rejects_changed_vision_settings(tmp_path) -> None:
    media_path = tmp_path / "source.mp4"
    media_path.write_bytes(b"stable-media")
    SourceMediaAnalysisCache(_settings(tmp_path)).store(
        _source(),
        media_path,
        _analysis(),
    )

    changed = SourceMediaAnalysisCache(
        _settings(tmp_path, source_vision_min_vertical_fit_score=8)
    )

    assert changed.load(_source(), media_path) is None


def test_analysis_cache_rejects_changed_segment_mining_settings(tmp_path) -> None:
    media_path = tmp_path / "source.mp4"
    media_path.write_bytes(b"stable-media")
    SourceMediaAnalysisCache(_settings(tmp_path)).store(
        _source(),
        media_path,
        _analysis(),
    )

    changed = SourceMediaAnalysisCache(
        _settings(
            tmp_path,
            source_segment_mining_enabled=True,
            source_segment_target_duration_seconds=39,
        )
    )

    assert changed.load(_source(), media_path) is None


def test_rejection_skip_list_is_reachable_without_the_media_file(tmp_path) -> None:
    """The verdict cache needs the download; this skip list must not."""

    settings = _settings(tmp_path)
    cache = SourceRejectionCache(settings)

    assert cache.is_rejected(_source()) is False

    cache.record(_source(), reason="combined media quality score is too low")

    assert cache.is_rejected(_source()) is True
    assert cache.rejection_reason(_source()) == (
        "combined media quality score is too low"
    )
    # The analysis cache globs *.json in its own directory; keep them apart.
    assert list(settings.source_analysis_cache_dir.glob("*.json")) == []
    rejection_files = list(
        (settings.source_analysis_cache_dir / "rejected").glob("*.json")
    )
    assert len(rejection_files) == 1
    assert stat.S_IMODE(rejection_files[0].stat().st_mode) == 0o600
    assert stat.S_IMODE(rejection_files[0].parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(settings.source_analysis_cache_dir.stat().st_mode) == 0o700


def test_rejection_skip_list_reopens_a_source_after_a_gate_change(tmp_path) -> None:
    SourceRejectionCache(_settings(tmp_path)).record(
        _source(),
        reason="combined media quality score is too low",
    )

    relaxed = SourceRejectionCache(_settings(tmp_path, source_analysis_min_score=1))

    assert relaxed.is_rejected(_source()) is False


def test_rejection_skip_list_reopens_when_short_edit_rescue_is_enabled(
    tmp_path,
) -> None:
    initial = _settings(tmp_path, min_source_duration_seconds=20)
    SourceRejectionCache(initial).record(
        _source(),
        reason="source cannot supply a 30 second edit",
    )

    rescue = SourceRejectionCache(
        _settings(
            tmp_path,
            min_source_duration_seconds=20,
            source_short_edit_rescue_enabled=True,
        )
    )

    assert rescue.is_rejected(_source()) is False


@pytest.mark.parametrize(
    ("field", "changed"),
    [
        ("source_min_video_bitrate_bps", 0),
        ("source_min_fps", 1.0),
        ("source_min_short_edge_pixels", 240),
        ("source_max_upscale_factor", 0.0),
        ("source_reject_ambiguous_aspect_ratios", True),
    ],
)
def test_rejection_skip_list_reopens_a_source_after_a_hard_gate_change(
    tmp_path,
    field: str,
    changed: object,
) -> None:
    """Hard-gate verdicts are recorded now, so their thresholds must fingerprint."""

    SourceRejectionCache(_settings(tmp_path)).record(
        _source(),
        reason="source bitrate is too low to preserve detail",
    )

    retuned = SourceRejectionCache(_settings(tmp_path, **{field: changed}))

    assert retuned.is_rejected(_source()) is False


@pytest.mark.parametrize(
    ("field", "changed"),
    [
        ("source_mark_max_crop_share", 0.1),
        ("source_mark_trim_min_seconds", 25.0),
    ],
)
def test_watermark_retirement_reopens_after_handling_policy_change(
    tmp_path,
    field: str,
    changed: object,
) -> None:
    SourceRejectionCache(_settings(tmp_path)).record(
        _source(),
        reason="source watermark unrepairable",
    )

    retuned = SourceRejectionCache(_settings(tmp_path, **{field: changed}))

    assert retuned.is_rejected(_source()) is False


def test_handling_policy_change_keeps_unrelated_rejections_retired(tmp_path) -> None:
    SourceRejectionCache(_settings(tmp_path)).record(
        _source(),
        reason="source bitrate is too low to preserve detail",
    )

    retuned = SourceRejectionCache(_settings(tmp_path, source_mark_max_crop_share=0.1))

    assert retuned.is_rejected(_source()) is True


def test_unrelated_analysis_change_keeps_watermark_rejection_retired(tmp_path) -> None:
    SourceRejectionCache(_settings(tmp_path)).record(
        _source(),
        reason="source watermark unrepairable",
    )

    retuned = SourceRejectionCache(
        _settings(tmp_path, source_analysis_min_score=1)
    )

    assert retuned.is_rejected(_source()) is True


def test_rejection_skip_list_reopens_after_a_watermark_template_change(
    tmp_path,
) -> None:
    templates = tmp_path / "templates"
    templates.mkdir()
    template = templates / "example_creator_d.wmtemplate.pgm"
    template.write_bytes(b"first-template")
    settings = _settings(tmp_path, source_watermark_template_dir=templates)
    cache = SourceRejectionCache(settings)
    cache.record(_source(), reason="source watermark unrepairable")

    template.write_bytes(b"improved-template")

    assert cache.is_rejected(_source()) is False


def test_rejection_skip_list_expires_with_the_analysis_cache_ttl(tmp_path) -> None:
    settings = _settings(tmp_path, source_analysis_cache_ttl_seconds=0)
    cache = SourceRejectionCache(settings)

    cache.record(_source(), reason="source is not a live tennis match")

    assert cache.is_rejected(_source()) is False


def test_rejection_skip_list_is_disabled_with_the_analysis_cache(tmp_path) -> None:
    settings = _settings(tmp_path, source_analysis_cache_enabled=False)
    cache = SourceRejectionCache(settings)

    cache.record(_source(), reason="source is not a live tennis match")

    assert cache.is_rejected(_source()) is False
    assert not (settings.source_analysis_cache_dir / "rejected").exists()
