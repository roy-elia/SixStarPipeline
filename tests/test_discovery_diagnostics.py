"""Tests for secret-free discovery failure diagnostics."""

from __future__ import annotations

import pytest

from config import Settings
from services.discovery_diagnostics import (
    classify_discovery_failure_logs,
    count_discovery_failure_reasons,
)
from services.media_analysis import (
    HardMediaRequirementError,
    SourceMediaAnalysisService,
)


def test_classifier_returns_only_fixed_codes_without_private_source_details() -> None:
    logs = [
        "Filtered 7 candidates below 50,000 views.",
        "Filtered 1 sources already published or queued for youtube_shorts.",
        "Rejected source 7000000000000000011: local vision did not confirm one "
        "coherent moment in the high-edit source.",
        "Scout found no source videos that met the quality gates.",
    ]

    reasons = classify_discovery_failure_logs(logs)

    assert reasons == (
        "view_floor",
        "already_used",
        "high_edit_incoherent",
    )
    assert "7000000000000000011" not in repr(reasons)


def test_classifier_uses_generic_fallback_for_unrecognized_exhaustion() -> None:
    assert classify_discovery_failure_logs(
        ["Scout found no source videos that met the quality gates."]
    ) == ("quality_gate_exhausted",)


def test_a_line_that_rejected_nothing_is_not_a_rejection() -> None:
    """Codes came from substring-matching the whole run log, so ordinary
    progress lines registered as gates. Every barren run in the ledger recorded
    the same three codes, which read like a ranking and was really a list of
    phrases that happened to appear. A gate must have dropped something.
    """

    logs = [
        "Scout evaluated example_creator_m: 8 videos, top clip has 412000 views.",
        "Source duration 42.0s is within limits.",
        "Selected candidate from the approved reuse-rights account list.",
        "Local media quality threshold is 55.",
    ]

    assert classify_discovery_failure_logs(logs) == ()


def test_reasons_carry_how_many_candidates_each_gate_dropped() -> None:
    """Gates legitimately fire together, so presence cannot rank them.

    Counting is what names the binding one: here the rights boundary removed
    one candidate and the view floor removed nine, and only the count says so.
    """

    logs = [
        "Filtered 1 sources outside the approved reuse-rights account list.",
        "Filtered 9 candidates below 15,000 views.",
        "Filtered 2 candidates outside 30-90s source duration.",
        "Scout found no source videos that met the quality gates.",
    ]

    assert count_discovery_failure_reasons(logs) == (
        ("view_floor", 9),
        ("technical_quality", 2),
        ("rights_excluded", 1),
    )


def test_an_uncounted_failure_still_registers_once() -> None:
    """A provider outage rejects no candidate and still has to be visible."""

    assert count_discovery_failure_reasons(
        ["Scout discovery failed with HTTPStatusError."]
    ) == (("provider_unavailable", 1),)


def test_the_unexpired_verdict_cache_is_counted_as_its_own_gate() -> None:
    """A pool suppressed by past verdicts is a different problem from a pool
    rejected by a live gate, and the fix is different too: one says the sources
    are stale, the other says a threshold is wrong. The cache filter runs on
    every repeat cycle and can remove most of the pool, so leaving it uncounted
    lets a small live gate look like the binding one purely by surviving.
    """

    assert count_discovery_failure_reasons(
        ["Filtered 9 sources rejected by an unexpired local analysis verdict."]
    ) == (("previously_rejected", 9),)


def test_a_reviewer_rejection_is_counted() -> None:
    """A human saying no is not a quality gate, and reads as exhaustion when it
    goes uncounted. It has to be separable from the automated filters. The
    older "earlier today" wording still sits in stored run logs.
    """

    assert count_discovery_failure_reasons(
        ["Filtered 2 sources already rejected in Telegram."]
    ) == (("reviewer_rejected", 2),)
    assert count_discovery_failure_reasons(
        ["Filtered 2 sources rejected in Telegram earlier today."]
    ) == (("reviewer_rejected", 2),)


def test_local_media_validation_counts_as_technical_quality() -> None:
    """The download-time media gate rejects real candidates and shares the
    taxonomy slot with the other media thresholds; uncounted it simply vanished.
    """

    assert count_discovery_failure_reasons(
        ["Filtered 7 candidates during local media validation."]
    ) == (("technical_quality", 7),)


def test_the_view_floor_needs_a_view_count_not_the_word_views() -> None:
    """"views." as a bare substring matched any line ending in a view count,
    which is why the floor looked like the binding gate on every single run.
    """

    assert classify_discovery_failure_logs(
        ["Filtered 3 candidates below the local media quality threshold."]
    ) == ("technical_quality",)
    assert classify_discovery_failure_logs(
        ["Filtered 3 candidates below 15,000 views."]
    ) == ("view_floor",)


def test_hard_gate_rejections_count_as_technical_quality() -> None:
    """The hard-requirement gates now reject under their own messages.

    They used to surface as "local analysis failed (ValueError)" and were
    counted as analysis faults. Each message is a quality judgment, so the
    funnel has to bill them to the same code as the other media gates - an
    unmatched line would drop its rejection from the funnel ledger, the
    reasons snapshot and the scout_failed reason counts.
    """

    logs = [
        "Rejected source 111: source bitrate is too low to preserve detail.",
        "Rejected source 222: the vertical fit would enlarge this source "
        "2.31x beyond its native resolution.",
        "Rejected source 333: source has an ambiguous pre-cropped aspect "
        "ratio instead of clean vertical or landscape framing.",
        "Rejected source 444: source resolution is too low on its short edge.",
        "Rejected source 555: probed source duration is outside configured "
        "bounds.",
        "Rejected source 666: source frame rate is too low.",
    ]

    assert count_discovery_failure_reasons(logs) == (("technical_quality", 6),)


def test_analysis_failure_with_embedded_cause_still_counts_as_local_analysis() -> None:
    """The failure reason now carries the exception message after the class.

    The classifier matches on the stable "local analysis failed" prefix, so
    the richer form must keep billing to the same code.
    """

    logs = [
        "Rejected source 748353: local analysis failed (RuntimeError: Unable "
        "to extract universal data for rehydration).",
    ]

    assert count_discovery_failure_reasons(logs) == (
        ("local_analysis_failed", 1),
    )


def test_every_live_hard_gate_message_bills_to_technical_quality() -> None:
    """Bind the real gate wording to the taxonomy, not a copy of it.

    The sibling test above pins today's phrases; this one provokes all seven
    gates through the real validator so a reworded message fails here instead
    of silently un-billing that gate in production.
    """

    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_segment_mining_enabled=True,
        source_segment_max_duration_seconds=240,
        source_min_short_edge_pixels=720,
        source_min_long_edge_pixels=1280,
        source_min_fps=23.5,
        source_min_video_bitrate_bps=600_000,
        source_max_upscale_factor=1.0,
        source_upscale_rescue_enabled=False,
        source_reject_ambiguous_aspect_ratios=True,
        _env_file=None,
    )
    one_gate_each = (
        (500, 1080, 1920, 60, 2_000_000),  # duration out of bounds
        (180, 640, 1920, 60, 2_000_000),  # short edge below floor
        (180, 800, 1200, 60, 2_000_000),  # long edge below floor
        (180, 1080, 1920, 20, 2_000_000),  # frame rate below floor
        (180, 1080, 1920, 60, 400_000),  # bitrate below floor
        (180, 900, 1600, 60, 2_000_000),  # vertical fit would enlarge 1.20x
        (180, 1440, 1920, 60, 2_000_000),  # ambiguous 0.75 aspect ratio
    )

    lines: list[str] = []
    for index, (duration, width, height, fps, bitrate) in enumerate(one_gate_each):
        with pytest.raises(HardMediaRequirementError) as caught:
            service._validate_hard_media_requirements(
                duration,
                width,
                height,
                fps,
                bitrate_bps=bitrate,
            )
        lines.append(f"Rejected source {index}: {caught.value}.")

    assert len({str(line) for line in lines}) == len(one_gate_each)
    assert count_discovery_failure_reasons(lines) == (
        ("technical_quality", len(one_gate_each)),
    )
