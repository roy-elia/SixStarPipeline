"""Tests for deterministic local highlight-window selection."""

from __future__ import annotations

import pytest

from services.highlight_miner import HighlightSegmentMiner


def _miner() -> HighlightSegmentMiner:
    return HighlightSegmentMiner(
        target_duration_seconds=36,
        scan_stride_seconds=3,
        max_scene_changes=1,
    )


def test_sustained_rally_with_late_crowd_payoff_is_selected() -> None:
    motion_samples = [
        (float(second), 12.0 if 72 <= second <= 100 else 1.0)
        for second in range(180)
    ]
    audio_samples = [
        (float(second), -10.0 if 96 <= second <= 102 else -40.0)
        for second in range(180)
    ]

    selected = _miner().best_window(
        duration_seconds=180,
        motion_samples=motion_samples,
        audio_samples=audio_samples,
    )

    assert selected.duration_seconds == 36
    assert selected.start_time <= 72
    assert selected.end_time >= 100
    assert selected.peak_audio_db == -10


def test_isolated_transition_spikes_do_not_beat_sustained_action() -> None:
    motion_samples: list[tuple[float, float]] = []
    for second in range(150):
        value = 7.0 if 75 <= second <= 112 else 1.0
        if second in {10, 15, 20, 25, 30}:
            value = 80.0
        motion_samples.append((float(second), value))

    selected = _miner().best_window(
        duration_seconds=150,
        motion_samples=motion_samples,
        audio_samples=[],
    )

    assert selected.start_time == 75
    assert selected.scene_change_count == 0


def test_actual_scene_cuts_penalize_fast_montage_over_continuous_rally() -> None:
    motion_samples = [
        (
            float(second),
            20.0 if 0 <= second <= 36 else 10.0 if 90 <= second <= 126 else 1.0,
        )
        for second in range(180)
    ]

    selected = _miner().best_window(
        duration_seconds=180,
        motion_samples=motion_samples,
        audio_samples=[],
        scene_change_times=[5, 10, 15, 20, 25, 30],
    )

    assert selected.start_time == 90
    assert selected.scene_change_count == 0


def test_selection_is_deterministic_for_equal_windows() -> None:
    motion_samples = [(float(second), 5.0) for second in range(120)]

    first = _miner().best_window(
        duration_seconds=120,
        motion_samples=motion_samples,
        audio_samples=[],
    )
    second = _miner().best_window(
        duration_seconds=120,
        motion_samples=motion_samples,
        audio_samples=[],
    )

    assert first == second
    assert first.start_time == 0


def test_best_windows_are_non_overlapping_and_cover_distinct_action_clusters() -> None:
    motion_samples = [
        (
            float(second),
            12.0 if 30 <= second <= 65 else 10.0 if 120 <= second <= 155 else 1.0,
        )
        for second in range(200)
    ]
    audio_samples = [
        (
            float(second),
            -10.0
            if second in range(60, 67) or second in range(150, 157)
            else -40.0,
        )
        for second in range(200)
    ]

    windows = _miner().best_non_overlapping_windows(
        duration_seconds=200,
        motion_samples=motion_samples,
        audio_samples=audio_samples,
        limit=2,
    )

    assert [(window.start_time, window.end_time) for window in windows] == [
        (30.0, 66.0),
        (120.0, 156.0),
    ]
    assert windows[0].end_time <= windows[1].start_time


def test_candidate_pool_reserves_non_overlapping_payoff_window() -> None:
    motion_samples = [
        (
            float(second),
            20.0
            if 0 <= second <= 36
            else 7.0
            if 90 <= second <= 126
            else 16.0
            if 150 <= second <= 186
            else 1.0,
        )
        for second in range(220)
    ]
    audio_samples = [
        (float(second), -5.0 if 120 <= second <= 126 else -40.0)
        for second in range(220)
    ]

    windows = _miner().best_non_overlapping_windows(
        duration_seconds=220,
        motion_samples=motion_samples,
        audio_samples=audio_samples,
        limit=2,
    )

    assert len(windows) == 2
    payoff_window = next(
        window
        for window in windows
        if window.start_time <= 90
        and window.end_time >= 126
        and window.payoff_score > 0
    )
    assert (
        payoff_window.start_time <= 90
        and payoff_window.end_time >= 126
        and payoff_window.payoff_score > 0
    )
    assert payoff_window.payoff_time is not None
    assert 120 <= payoff_window.payoff_time <= 126


def test_payoff_time_prefers_audio_over_motion_when_audio_exists() -> None:
    payoff_time = HighlightSegmentMiner.strongest_payoff_time(
        start=90,
        end=126,
        motion_samples=[(124.0, 100.0)],
        audio_samples=[(121.0, -8.0), (125.0, -20.0)],
    )

    assert payoff_time == 121


def test_non_overlapping_window_limit_must_be_positive() -> None:
    with pytest.raises(ValueError, match="limit"):
        _miner().best_non_overlapping_windows(
            duration_seconds=120,
            motion_samples=[(0.0, 1.0)],
            audio_samples=[],
            limit=0,
        )


def test_no_motion_samples_fail_closed() -> None:
    with pytest.raises(ValueError, match="no scorable"):
        _miner().best_window(
            duration_seconds=180,
            motion_samples=[],
            audio_samples=[(1.0, -10.0)],
        )


@pytest.mark.parametrize(
    ("target", "stride"),
    [(19.0, 3.0), (46.0, 3.0), (36.0, 0.0), (36.0, 37.0)],
)
def test_invalid_miner_bounds_are_rejected(target: float, stride: float) -> None:
    with pytest.raises(ValueError):
        HighlightSegmentMiner(
            target_duration_seconds=target,
            scan_stride_seconds=stride,
            max_scene_changes=1,
        )


def test_short_rescue_target_is_representable() -> None:
    miner = HighlightSegmentMiner(
        target_duration_seconds=22,
        scan_stride_seconds=3,
        max_scene_changes=1,
    )

    selected = miner.best_window(
        duration_seconds=25,
        motion_samples=[(float(second), 5.0) for second in range(25)],
        audio_samples=[],
    )

    assert selected.duration_seconds == 22
