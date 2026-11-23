"""Choosing when the sign-off tag appears.

The tag used to mount at frame 0, which drops it on the hook — the busiest,
most attention-carrying moment of the edit. It belongs on a lull instead: a
stretch where the shot is steady and nothing is being missed behind it.

Motion is measured on the source, then read through the clip plan so the answer
comes back in output frames. Only the selection arithmetic is covered here; the
ffmpeg pass that produces the samples is exercised by the render tests.
"""

from __future__ import annotations

from services.renderer import (
    choose_mark_anchor,
    output_motion_series,
    quietest_window_start,
)


def test_the_calmest_stretch_wins() -> None:
    #        idx 0    1    2    3    4    5    6
    motion = [9.0, 8.0, 1.0, 1.0, 1.0, 7.0, 9.0]

    assert quietest_window_start(motion, 3) == 2


def test_a_lone_dip_does_not_beat_a_sustained_lull() -> None:
    """A single quiet frame inside chaos is not somewhere to put a six-second tag."""

    motion = [0.0, 9.0, 9.0, 2.0, 2.0, 2.0]

    assert quietest_window_start(motion, 3) == 3


def test_a_window_longer_than_the_edit_starts_at_the_beginning() -> None:
    assert quietest_window_start([5.0, 4.0], 10) == 0
    assert quietest_window_start([], 10) == 0


def test_motion_is_read_through_the_clip_plan_into_output_frames() -> None:
    """Output frame N shows the source time the clip plan puts there.

    Source samples are 1s apart here. The edit takes source 3-5s and then
    source 0-2s, so the second half of the output shows the calm opening even
    though it is the loud middle of the source that sits at the same clock time.
    """

    source_motion = [1.0, 1.0, 9.0, 9.0, 9.0]  # calm 0-2s, loud 3-5s
    clips = [
        {"startInSeconds": 3.0, "endInSeconds": 5.0, "playbackRate": 1.0},
        {"startInSeconds": 0.0, "endInSeconds": 2.0, "playbackRate": 1.0},
    ]

    series = output_motion_series(
        source_motion,
        source_sample_rate=1.0,
        clips=clips,
        fps=1.0,
    )

    assert series == [9.0, 9.0, 1.0, 1.0]
    # so the tag belongs in the back half, where the reused opening is calm
    assert quietest_window_start(series, 2) == 2


def test_the_bottom_is_kept_when_both_bands_are_similar() -> None:
    """Bottom is the house position; it takes a real difference to move."""

    assert choose_mark_anchor(top_energy=10.0, bottom_energy=10.0) == "bottom"
    # Marginally busier at the bottom is not enough to justify moving.
    assert choose_mark_anchor(top_energy=9.0, bottom_energy=10.0) == "bottom"


def test_a_busy_bottom_sends_the_mark_to_the_top() -> None:
    """Burned-in captions sit low on a lot of these sources."""

    assert choose_mark_anchor(top_energy=4.0, bottom_energy=30.0) == "top"


def test_a_busy_top_keeps_the_mark_at_the_bottom() -> None:
    assert choose_mark_anchor(top_energy=30.0, bottom_energy=4.0) == "bottom"


def test_two_dead_bands_keep_the_house_position() -> None:
    """Nothing measured anywhere means no reason to move."""

    assert choose_mark_anchor(top_energy=0.0, bottom_energy=0.0) == "bottom"


def test_a_sped_up_clip_advances_through_the_source_faster() -> None:
    """At 2x, one output frame covers two source samples."""

    source_motion = [1.0, 2.0, 3.0, 4.0]
    clips = [
        {"startInSeconds": 0.0, "endInSeconds": 4.0, "playbackRate": 2.0},
    ]

    series = output_motion_series(
        source_motion,
        source_sample_rate=1.0,
        clips=clips,
        fps=1.0,
    )

    assert series == [1.0, 3.0]
