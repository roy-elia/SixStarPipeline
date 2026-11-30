"""One place for the effective source-watermark handling policy.

The strict profile intentionally values a clean frame over keeping a marginal
candidate.  Callers use these helpers instead of reading the individual knobs
directly so an old permissive environment value cannot quietly weaken only one
stage of the avoidance ladder.
"""

from __future__ import annotations

from config import Settings


STRICT_WATERMARK_QUALITY_PROFILE = "strict"


def strict_watermark_quality(settings: Settings) -> bool:
    """Return whether quality-first fail-closed behaviour is active."""

    return settings.source_watermark_quality_profile == (
        STRICT_WATERMARK_QUALITY_PROFILE
    )


def effective_source_mark_crop_share(settings: Settings) -> float:
    """Largest frame dimension share that may be cropped away to avoid a mark."""

    return 0.0 if strict_watermark_quality(settings) else settings.source_mark_max_crop_share


def avoided_source_mark_auto_approval_enabled(settings: Settings) -> bool:
    """Whether an avoided source mark may bypass human Telegram review."""

    return (
        not strict_watermark_quality(settings)
        and settings.auto_approve_avoided_source_marks
    )
