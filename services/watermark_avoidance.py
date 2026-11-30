"""Choose a clean stretch of source rather than using a marked one.

The pipeline never erases or paints over another creator's mark. Moving or
trimming the edit past a mark changes no pixel: those frames never carried it.

This module answers the one question that decides it: given the
marks the detector actually found, is there a nearby stretch the same edit
would fit into cleanly? It is deliberately free of I/O and of renderer types so
the rule can be exercised directly.

Only scanned footage counts as clean. Footage outside the scanned range is
unknown - the detector narrows its window to what the edit uses precisely
because scanning more does not fit the time budget - and treating unknown as
safe would move the edit onto a mark nobody looked for.
"""

from __future__ import annotations

from collections.abc import Sequence

#: Granularity of the offsets considered, in seconds. The detector samples at
#: 4fps, so finer steps would claim a precision the marks are not known to.
_STEP_SECONDS = 0.25


def _overlaps(
    start: float,
    end: float,
    marked: Sequence[tuple[float, float]],
) -> bool:
    return any(start < mark_end and mark_start < end for mark_start, mark_end in marked)


def clean_window_offset(
    *,
    clips: Sequence[tuple[float, float]],
    marked: Sequence[tuple[float, float]],
    scanned: tuple[float, float],
) -> float | None:
    """The smallest shift that clears every clip of every mark, or ``None``.

    Every clip moves by the same offset, so the edit's internal timing - the
    gaps the strategist chose between blocks - is preserved exactly. The
    smallest workable shift wins, because the window it starts from is an
    editorial decision and a mark is the only reason to overrule it.

    ``None`` means there is no clean stretch in what was scanned. That is a
    real answer and the caller must handle it: returning the least-bad offset
    would put the mark back into the edit while reporting it avoided.
    """

    if not clips:
        return None
    if not marked:
        return 0.0

    span_start = min(start for start, _ in clips)
    span_end = max(end for _, end in clips)
    scan_start, scan_end = scanned
    if span_end <= span_start or scan_end <= scan_start:
        return None
    if span_end - span_start > scan_end - scan_start:
        # The edit is longer than the footage anyone looked at; no shift of it
        # can be known to be clean.
        return None

    if not _overlaps(span_start, span_end, marked) and (
        scan_start <= span_start and span_end <= scan_end
    ):
        return 0.0

    # Offsets are tried nearest-first in both directions, so the first that
    # works is the least disturbance to the chosen moment.
    earliest = scan_start - span_start
    latest = scan_end - span_end
    if latest < earliest:
        return None

    steps = int((latest - earliest) / _STEP_SECONDS) + 1
    candidates = sorted(
        (earliest + index * _STEP_SECONDS for index in range(steps)),
        key=lambda offset: (abs(offset), offset),
    )
    # The exact bound is worth trying even when the grid steps past it.
    for offset in (*candidates, latest):
        if offset < earliest or offset > latest:
            continue
        if any(_overlaps(start + offset, end + offset, marked) for start, end in clips):
            continue
        return offset
    return None


def clean_runs(
    *,
    marked: Sequence[tuple[float, float]],
    scanned: tuple[float, float],
) -> list[tuple[float, float]]:
    """The stretches of scanned footage no mark touches, in time order."""

    scan_start, scan_end = scanned
    if scan_end <= scan_start:
        return []
    blocks = sorted(
        (max(scan_start, start), min(scan_end, end))
        for start, end in marked
        if min(scan_end, end) > max(scan_start, start)
    )
    runs: list[tuple[float, float]] = []
    cursor = scan_start
    for start, end in blocks:
        if start > cursor:
            runs.append((cursor, start))
        cursor = max(cursor, end)
    if cursor < scan_end:
        runs.append((cursor, scan_end))
    return runs


def clean_window_trim(
    *,
    clips: Sequence[tuple[float, float]],
    marked: Sequence[tuple[float, float]],
    scanned: tuple[float, float],
    minimum_seconds: float,
) -> tuple[float, float] | None:
    """A shorter window on clean footage, when no shift of the full edit fits.

    ``clean_window_offset`` preserves the edit's length and moves it whole. When
    the mark sits far enough inside the scanned range that no whole-edit shift
    clears it, a shorter clean edit is the next choice.

    Never lengthens the edit, and never returns a run shorter than
    ``minimum_seconds`` - a clip too short to post is not an improvement on a
    marked one, and the caller still has the crop to try. Ties go to the
    run nearest the strategist's original start, for the same reason the shift
    is tried nearest-first: the chosen moment is an editorial decision and the
    mark is the only reason to overrule it.
    """

    if not clips or minimum_seconds <= 0:
        return None
    span_start = min(start for start, _ in clips)
    span_end = max(end for _, end in clips)
    if span_end <= span_start:
        return None

    best: tuple[float, float] | None = None
    best_key: tuple[float, float] | None = None
    for run_start, run_end in clean_runs(marked=marked, scanned=scanned):
        length = min(run_end - run_start, span_end - span_start)
        if length < minimum_seconds:
            continue
        if length >= span_end - span_start:
            # A run that holds the whole edit is a shift, and
            # `clean_window_offset` searches the same range and will have found
            # it. Returning it here would duplicate that answer under a name
            # that says footage was given up when none was.
            continue
        # Keep the trimmed window as close to the original start as the run
        # allows, so the edit lands on the nearest usable footage rather than
        # at an arbitrary edge of it.
        start = min(max(span_start, run_start), run_end - length)
        candidate = (start, start + length)
        key = (-length, abs(start - span_start))
        if best_key is None or key < best_key:
            best, best_key = candidate, key
    return best
