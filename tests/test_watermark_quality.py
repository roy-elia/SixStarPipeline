"""Strict source-watermark handling is one coherent fail-closed policy."""

from config import Settings
from services.watermark_quality import (
    avoided_source_mark_auto_approval_enabled,
    effective_source_mark_crop_share,
)


def test_strict_profile_overrides_every_permissive_avoidance_knob() -> None:
    settings = Settings(
        mock_mode=True,
        source_rights_confirmed=True,
        source_watermark_cleanup_accounts={"licensed_source"},
        source_watermark_quality_profile="strict",
        source_mark_max_crop_share=0.3,
        auto_approve_avoided_source_marks=True,
        _env_file=None,
    )

    assert effective_source_mark_crop_share(settings) == 0.0
    assert avoided_source_mark_auto_approval_enabled(settings) is False


def test_balanced_profile_keeps_explicit_operator_tradeoffs() -> None:
    settings = Settings(
        mock_mode=True,
        source_rights_confirmed=True,
        source_watermark_cleanup_accounts={"licensed_source"},
        source_watermark_quality_profile="balanced",
        source_mark_max_crop_share=0.15,
        auto_approve_avoided_source_marks=True,
        _env_file=None,
    )

    assert effective_source_mark_crop_share(settings) == 0.15
    assert avoided_source_mark_auto_approval_enabled(settings) is True
