"""One place for the effective source-watermark quality policy.

The strict profile intentionally values a clean frame over keeping a marginal
candidate.  Callers use these helpers instead of reading the individual knobs
directly so an old permissive environment value cannot quietly weaken only one
stage of the cleanup ladder.
"""

from __future__ import annotations

from config import Settings


STRICT_WATERMARK_QUALITY_PROFILE = "strict"
STRICT_CLEAN_PLATE_MIN_DONOR_DEPTH = 10


def strict_watermark_quality(settings: Settings) -> bool:
    """Return whether quality-first fail-closed behaviour is active."""

    return settings.source_watermark_quality_profile == (
        STRICT_WATERMARK_QUALITY_PROFILE
    )


def effective_clean_plate_subject_limit(settings: Settings) -> int:
    """Maximum repaired pixels allowed to touch a moving subject."""

    return 0 if strict_watermark_quality(settings) else settings.clean_plate_max_subject_pixels


def effective_clean_plate_guessed_limit(settings: Settings) -> float:
    """Maximum share of a repaired frame that may be invented."""

    return 0.0 if strict_watermark_quality(settings) else settings.clean_plate_max_guessed_share


def effective_clean_plate_min_donor_depth(settings: Settings) -> int:
    """Minimum number of real observations supporting any repaired pixel."""

    return STRICT_CLEAN_PLATE_MIN_DONOR_DEPTH if strict_watermark_quality(settings) else 1


def effective_source_mark_cover_share(settings: Settings) -> float:
    """Largest picture share an opaque replacement plate may occupy."""

    return 0.0 if strict_watermark_quality(settings) else settings.source_mark_cover_max_share


def effective_source_mark_crop_share(settings: Settings) -> float:
    """Largest frame dimension share that cleanup may crop away."""

    return 0.0 if strict_watermark_quality(settings) else settings.source_mark_max_crop_share


def source_mark_refinement_enabled(settings: Settings) -> bool:
    """Whether to run the additional full-rate footprint refinement pass."""

    return (
        not strict_watermark_quality(settings)
        and settings.source_mark_refine_per_frame
    )


def avoided_source_mark_auto_approval_enabled(settings: Settings) -> bool:
    """Whether a non-repair cleanup may bypass human Telegram review."""

    return (
        not strict_watermark_quality(settings)
        and settings.auto_approve_avoided_source_marks
    )


def watermark_repair_backend_allowed(settings: Settings) -> bool:
    """Return whether the configured repair backend meets the profile."""

    return (
        settings.video_inpainting_backend == "clean_plate_local"
        if strict_watermark_quality(settings)
        else settings.video_inpainting_backend != "disabled"
    )
