"""Strict source-watermark quality is one coherent fail-closed policy."""

import pytest

from config import Settings
from models import WatermarkRepairQA
from services.watermark_quality import (
    avoided_source_mark_auto_approval_enabled,
    effective_clean_plate_guessed_limit,
    effective_clean_plate_min_donor_depth,
    effective_clean_plate_subject_limit,
    effective_source_mark_cover_share,
    effective_source_mark_crop_share,
    source_mark_refinement_enabled,
    watermark_repair_backend_allowed,
)


def test_strict_profile_overrides_every_permissive_cleanup_knob() -> None:
    settings = Settings(
        mock_mode=True,
        source_rights_confirmed=True,
        source_watermark_cleanup_accounts={"licensed_source"},
        source_watermark_quality_profile="strict",
        video_inpainting_backend="vsr_local",
        vsr_license_reference="reviewed-test-license",
        clean_plate_max_subject_pixels=1800,
        clean_plate_max_guessed_share=0.25,
        source_mark_cover_max_share=0.2,
        source_mark_max_crop_share=0.3,
        source_mark_refine_per_frame=True,
        auto_approve_avoided_source_marks=True,
        _env_file=None,
    )

    assert effective_clean_plate_subject_limit(settings) == 0
    assert effective_clean_plate_guessed_limit(settings) == 0.0
    assert effective_clean_plate_min_donor_depth(settings) == 10
    assert effective_source_mark_cover_share(settings) == 0.0
    assert effective_source_mark_crop_share(settings) == 0.0
    assert source_mark_refinement_enabled(settings) is False
    assert avoided_source_mark_auto_approval_enabled(settings) is False
    assert watermark_repair_backend_allowed(settings) is False


def test_balanced_profile_keeps_explicit_operator_tradeoffs() -> None:
    settings = Settings(
        mock_mode=True,
        source_rights_confirmed=True,
        source_watermark_cleanup_accounts={"licensed_source"},
        source_watermark_quality_profile="balanced",
        video_inpainting_backend="vsr_local",
        vsr_license_reference="reviewed-test-license",
        clean_plate_max_subject_pixels=120,
        clean_plate_max_guessed_share=0.02,
        source_mark_cover_max_share=0.1,
        source_mark_max_crop_share=0.15,
        source_mark_refine_per_frame=True,
        auto_approve_avoided_source_marks=True,
        _env_file=None,
    )

    assert effective_clean_plate_subject_limit(settings) == 120
    assert effective_clean_plate_guessed_limit(settings) == 0.02
    assert effective_clean_plate_min_donor_depth(settings) == 1
    assert effective_source_mark_cover_share(settings) == 0.1
    assert effective_source_mark_crop_share(settings) == 0.15
    assert source_mark_refinement_enabled(settings) is True
    assert avoided_source_mark_auto_approval_enabled(settings) is True
    assert watermark_repair_backend_allowed(settings) is True


def test_repair_qa_model_refuses_a_self_inconsistent_pass() -> None:
    values = {
        "profile": "strict",
        "regions_checked": 1,
        "frames_checked": 100,
        "frames_repaired": 20,
        "frames_without_donor": 0,
        "max_subject_pixels": 0,
        "subject_pixels_limit": 0,
        "worst_guessed_share": 0.0,
        "guessed_share_limit": 0.0,
        "min_donor_depth": 10,
        "donor_depth_minimum": 10,
        "checks_passed": ["subject", "containment", "coverage", "timing"],
        "evidence_sha256": "a" * 64,
    }

    with pytest.raises(ValueError, match="missing donors"):
        WatermarkRepairQA(**{**values, "frames_without_donor": 1})
    with pytest.raises(ValueError, match="subject-contact"):
        WatermarkRepairQA(**{**values, "max_subject_pixels": 1})
    with pytest.raises(ValueError, match="donor-depth"):
        WatermarkRepairQA(**{**values, "min_donor_depth": 9})


def test_repair_qa_schema_two_requires_artifact_checks_and_valid_visual_evidence() -> None:
    values = {
        "profile": "strict",
        "verification_schema": 2,
        "regions_checked": 1,
        "frames_checked": 100,
        "frames_repaired": 20,
        "frames_without_donor": 0,
        "max_subject_pixels": 0,
        "subject_pixels_limit": 0,
        "worst_guessed_share": 0.0,
        "guessed_share_limit": 0.0,
        "min_donor_depth": 10,
        "donor_depth_minimum": 10,
        "max_seam_excess": 3.0,
        "seam_excess_limit": 4.0,
        "max_flicker_excess": 2.0,
        "flicker_excess_limit": 3.0,
        "shot_boundaries_respected": True,
        "preview_sha256": ["b" * 64],
        "checks_passed": [
            "subject",
            "residual",
            "containment",
            "coverage",
            "timing",
            "seam",
            "flicker",
        ],
        "evidence_sha256": "a" * 64,
    }

    WatermarkRepairQA(**values)
    with pytest.raises(ValueError, match="seam limit"):
        WatermarkRepairQA(**{**values, "max_seam_excess": 5.0})
    with pytest.raises(ValueError, match="flicker limit"):
        WatermarkRepairQA(**{**values, "max_flicker_excess": 4.0})
    with pytest.raises(ValueError, match="shot boundary"):
        WatermarkRepairQA(**{**values, "shot_boundaries_respected": False})
    with pytest.raises(ValueError, match="preview digests"):
        WatermarkRepairQA(**{**values, "preview_sha256": ["not-a-digest"]})
