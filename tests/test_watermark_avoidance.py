"""Move the edit off the mark instead of painting over it.

Repairing a mark that sits on live footage cannot be clean: the mask is a
bounding rectangle, so co-located content - a broadcast scoreboard, in the
measured case - is erased with the mark and replaced by whatever the model
invents. Trimming past a mark is exact, because those frames never carried it.

So when the detector finds a mark inside the window the edit uses, the first
question is not "how well can this be repaired" but "is there a clean stretch
nearby". Only what was actually scanned counts as clean; unscanned footage is
unknown, not safe.
"""

from __future__ import annotations

from services.watermark_avoidance import clean_window_offset


def test_no_marks_needs_no_shift() -> None:
    assert clean_window_offset(
        clips=[(10.0, 40.0)], marked=[], scanned=(0.0, 120.0)
    ) == 0.0


def test_a_clip_clear_of_the_marks_is_left_where_the_strategist_put_it() -> None:
    """The chosen moment is an editorial decision; only a mark overrides it."""

    assert clean_window_offset(
        clips=[(60.0, 90.0)], marked=[(10.0, 15.0)], scanned=(0.0, 120.0)
    ) == 0.0


def test_the_edit_shifts_clear_of_a_mark_it_overlaps() -> None:
    offset = clean_window_offset(
        clips=[(10.0, 40.0)], marked=[(12.0, 15.0)], scanned=(0.0, 120.0)
    )

    assert offset is not None
    start, end = 10.0 + offset, 40.0 + offset
    assert not (start < 15.0 and 12.0 < end), "still overlaps the mark"
    assert 0.0 <= start and end <= 120.0


def test_the_smallest_shift_wins_so_the_moment_moves_least() -> None:
    """A clip can escape a mark forwards or backwards; take the nearer one."""

    offset = clean_window_offset(
        clips=[(20.0, 50.0)], marked=[(18.0, 22.0)], scanned=(0.0, 200.0)
    )

    assert offset is not None
    # Backwards is 4s of movement here, forwards is 2s.
    assert abs(offset) <= 4.0


def test_the_shift_never_leaves_the_scanned_range() -> None:
    """Unscanned footage is unknown, not clean - it may carry the same mark."""

    offset = clean_window_offset(
        clips=[(10.0, 40.0)], marked=[(12.0, 15.0)], scanned=(0.0, 45.0)
    )

    if offset is not None:
        assert 10.0 + offset >= 0.0
        assert 40.0 + offset <= 45.0


def test_a_multi_clip_edit_keeps_its_internal_timing() -> None:
    """Clips are shifted together; the edit's structure is not the problem."""

    clips = [(10.0, 20.0), (25.0, 40.0)]
    offset = clean_window_offset(
        clips=clips, marked=[(15.0, 17.0)], scanned=(0.0, 200.0)
    )

    assert offset is not None
    shifted = [(s + offset, e + offset) for s, e in clips]
    assert shifted[1][0] - shifted[0][1] == 5.0
    for start, end in shifted:
        assert not (start < 17.0 and 15.0 < end)


def test_no_room_reports_none_rather_than_a_bad_window() -> None:
    """A source with no clean stretch has to say so, so the caller can decide.

    Silently returning the least-bad offset would put the mark back in the edit
    while claiming it had been avoided.
    """

    assert (
        clean_window_offset(
            clips=[(0.0, 30.0)], marked=[(0.0, 35.0)], scanned=(0.0, 35.0)
        )
        is None
    )


def test_a_mark_spanning_everything_scanned_reports_none() -> None:
    assert (
        clean_window_offset(
            clips=[(5.0, 20.0)], marked=[(0.0, 60.0)], scanned=(0.0, 60.0)
        )
        is None
    )


# --- trimming onto clean footage when no shift fits -------------------------


def test_a_mark_in_the_middle_leaves_no_shift_but_two_clean_runs() -> None:
    """The @example_creator_c case: 30s edit, mark 14.25-20.00s, 34.5s source."""

    from services.watermark_avoidance import clean_runs, clean_window_offset

    marked = [(14.25, 20.0)]
    scanned = (0.0, 34.07)
    assert clean_window_offset(
        clips=[(3.0, 33.0)], marked=marked, scanned=scanned
    ) is None, "no shift of a 30s edit can clear a 5.75s mark in 34s of footage"
    assert clean_runs(marked=marked, scanned=scanned) == [(0.0, 14.25), (20.0, 34.07)]


def test_the_trim_takes_the_longest_clean_run_and_never_lengthens() -> None:
    from services.watermark_avoidance import clean_window_trim

    trimmed = clean_window_trim(
        clips=[(3.0, 33.0)],
        marked=[(14.25, 20.0)],
        scanned=(0.0, 34.07),
        minimum_seconds=12.0,
    )
    assert trimmed is not None
    start, end = trimmed
    assert end - start <= 30.0, "a trim must never make the edit longer"
    assert (end - start) >= 12.0
    # The head run is 14.25s against the tail's 14.07s, so the head wins.
    assert (round(start, 2), round(end, 2)) == (0.0, 14.25)


def test_a_run_shorter_than_the_floor_is_refused() -> None:
    """A clip too short to post is not an improvement on a marked one.

    Refusing here matters: the ladder still has the repair and the crop below
    it, and silently returning a 4s clip would spend the candidate on something
    nobody would publish.
    """

    from services.watermark_avoidance import clean_window_trim

    assert clean_window_trim(
        clips=[(3.0, 33.0)],
        marked=[(4.0, 30.0)],
        scanned=(0.0, 34.07),
        minimum_seconds=12.0,
    ) is None


def test_trimming_is_disabled_by_a_zero_floor() -> None:
    from services.watermark_avoidance import clean_window_trim

    assert clean_window_trim(
        clips=[(3.0, 33.0)],
        marked=[(14.25, 20.0)],
        scanned=(0.0, 34.07),
        minimum_seconds=0.0,
    ) is None


def test_the_trim_stays_inside_the_scanned_range() -> None:
    """Unscanned footage is unknown, not clean - the same rule the shift obeys."""

    from services.watermark_avoidance import clean_window_trim

    trimmed = clean_window_trim(
        clips=[(3.0, 33.0)],
        marked=[(0.0, 12.0)],
        scanned=(0.0, 20.0),
        minimum_seconds=5.0,
    )
    assert trimmed is not None
    start, end = trimmed
    assert start >= 12.0 and end <= 20.0


def test_a_run_that_holds_the_whole_edit_is_left_to_the_shift() -> None:
    """A trim that gives up no footage is a shift wearing the wrong name.

    `clean_window_offset` searches the same range, so it has already found this
    answer. Returning it here too would report "trimmed the edit" on a render
    that lost nothing, and would put a second, competing implementation of the
    shift into the ladder.
    """

    from services.watermark_avoidance import clean_window_offset, clean_window_trim

    clips = [(3.0, 13.0)]          # 10s edit
    marked = [(20.0, 22.0)]        # mark nowhere near it
    scanned = (0.0, 34.0)

    assert clean_window_offset(clips=clips, marked=marked, scanned=scanned) == 0.0
    assert clean_window_trim(
        clips=clips, marked=marked, scanned=scanned, minimum_seconds=5.0
    ) is None


def test_the_trim_still_fires_when_only_a_shorter_run_exists() -> None:
    from services.watermark_avoidance import clean_window_offset, clean_window_trim

    clips = [(3.0, 33.0)]
    marked = [(14.25, 20.0)]
    scanned = (0.0, 34.07)
    assert clean_window_offset(clips=clips, marked=marked, scanned=scanned) is None
    trimmed = clean_window_trim(
        clips=clips, marked=marked, scanned=scanned, minimum_seconds=12.0
    )
    assert trimmed is not None and trimmed[1] - trimmed[0] < 30.0


def test_the_trim_floor_cannot_produce_an_unpublishable_render() -> None:
    """The two numbers have to agree, and once they did not.

    `validate_rendered_media` rejects any render outside 20-45s. The trim floor
    was set to 12s as a judgement about what is worth posting, which meant the
    ladder would happily trim a 30s edit to 13s, hand it to the renderer, and
    have the render thrown away by a check nobody had connected it to. The
    watermark was handled correctly and the candidate was lost anyway.

    The floor is now derived from the publishable minimum rather than chosen, so
    this asserts the relationship holds for whatever the operator sets.
    """

    from config import Settings
    from models import (
        PREFERRED_TARGET_RENDER_SECONDS,
        RENDER_DURATION_TOLERANCE_SECONDS,
    )

    floor = Settings(_env_file=None).source_mark_trim_min_seconds
    preferred = PREFERRED_TARGET_RENDER_SECONDS - RENDER_DURATION_TOLERANCE_SECONDS
    assert floor >= preferred, (
        f"a trim to {floor}s renders a video that validate_rendered_media "
        f"unexpectedly shortens the preferred output below {preferred}s"
    )


def test_a_trim_is_refused_when_no_clean_run_is_publishable() -> None:
    """The real @example_creator_c case: clean runs of 11.25s and 14.07s, both too short.

    Refusing here is the point. The ladder still has the repair below it, and a
    render that cannot be published is worse than one that was never made.
    """

    from services.watermark_avoidance import clean_window_trim

    assert clean_window_trim(
        clips=[(3.0, 33.0)],
        marked=[(14.25, 20.0)],
        scanned=(0.0, 34.07),
        minimum_seconds=29.4,
    ) is None
