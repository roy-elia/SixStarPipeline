"""Per-account source-watermark template matching.

Two generations of shape-agnostic "is this an overlay?" detection found the real
creator mark and also fired on clean broadcast footage, which is strictly worse:
inpainting is destructive, so a false positive permanently smears footage that was
fine. The detector now matches a stored binary mask of one specific creator's
wordmark, so broadcast furniture cannot match by construction.

Every template in this module is synthesised in the test. No real creator mark is
ever committed.
"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

import services.renderer as renderer_module
from config import Settings
from services.renderer import (
    VideoRenderService,
    build_watermark_template,
    decode_watermark_template_pgm,
    encode_watermark_template_pgm,
    normalize_watermark_template_handle,
)

SCAN_WIDTH = renderer_module._WATERMARK_SCAN_WIDTH
SCAN_HEIGHT = renderer_module._WATERMARK_SCAN_HEIGHT
SCAN_FPS = renderer_module._WATERMARK_SCAN_FPS
FRAME_PIXELS = renderer_module._WATERMARK_FRAME_PIXELS


# --- mask synthesis --------------------------------------------------------


def _blank() -> bytearray:
    return bytearray(FRAME_PIXELS)


def _fill(
    mask: bytearray,
    *,
    x: int,
    y: int,
    width: int,
    height: int,
    value: int = 1,
) -> None:
    """Paint a solid rectangle into a scan-crop mask."""

    for row in range(y, min(y + height, SCAN_HEIGHT)):
        offset = row * SCAN_WIDTH
        start = offset + max(0, x)
        end = offset + min(x + width, SCAN_WIDTH)
        if end > start:
            mask[start:end] = bytes([value]) * (end - start)


#: Irregular stroke geometry standing in for a creator wordmark: ``(dx, dy, height)``
#: per 4px-wide stroke. The spacing and heights are deliberately aperiodic, so a
#: shifted copy of the shape does not align with itself - a periodic comb would.
_WORDMARK_STROKES = (
    (0, 0, 31),
    (9, 7, 24),
    (21, 0, 31),
    (30, 13, 18),
    (44, 0, 31),
    (53, 7, 24),
    (67, 0, 31),
    (80, 3, 28),
)
_WORDMARK_WIDTH = 84
_WORDMARK_HEIGHT = 41
_WORDMARK_POPULATION = sum(4 * height for _dx, _dy, height in _WORDMARK_STROKES) + (
    _WORDMARK_WIDTH * 3
)


def _wordmark(*, x: int = 100, y: int = 100) -> bytearray:
    """A sparse, aperiodic stroke-and-underline shape: the synthetic mark."""

    mask = _blank()
    for delta_x, delta_y, height in _WORDMARK_STROKES:
        _fill(mask, x=x + delta_x, y=y + delta_y, width=4, height=height)
    _fill(mask, x=x, y=y + 38, width=_WORDMARK_WIDTH, height=3)
    return mask


def _partial_wordmark(strokes: int, *, x: int = 100, y: int = 100) -> bytearray:
    """The mark part-drawn, standing in for a frame of its fade animation.

    Only the leading ``strokes`` are painted and the underline is omitted, so the
    shape is a genuine subset of the template. IoU then reduces to
    ``drawn / population``, which is what puts these frames between the fade and
    core thresholds without any tuning.
    """

    mask = _blank()
    for delta_x, delta_y, height in _WORDMARK_STROKES[:strokes]:
        _fill(mask, x=x + delta_x, y=y + delta_y, width=4, height=height)
    return mask


def _rotated_wordmark(*, x: int = 100, y: int = 100) -> bytearray:
    """The same strokes turned on their side, filling the same bounding box.

    Same footprint, comparable pixel count, different shape. Bare overlap stays
    high here; IoU does not.
    """

    mask = _blank()
    for delta_x, delta_y, length in _WORDMARK_STROKES:
        _fill(
            mask,
            x=x + delta_y,
            y=y + delta_x // 2,
            width=length,
            height=4,
        )
    _fill(mask, x=x + _WORDMARK_WIDTH - 3, y=y, width=3, height=_WORDMARK_HEIGHT)
    return mask


def _payload(frames: list[bytearray]) -> bytes:
    """Pack synthesised crop masks the way the ffmpeg prefilter now delivers them.

    The cases below describe masks in the old scan-crop coordinates. The
    detector reads whole bit-packed frames now, so each crop is placed back
    exactly where that crop used to sit - the scenarios keep their meaning and
    only the transport changes.
    """

    frame_width = renderer_module.VERTICAL_WIDTH
    frame_height = renderer_module.VERTICAL_HEIGHT
    row_bytes = frame_width // 8
    scan_x = renderer_module._WATERMARK_SCAN_X
    scan_y = renderer_module._WATERMARK_SCAN_Y
    out = bytearray()
    for frame in frames:
        rows = [0] * frame_height
        for row in range(SCAN_HEIGHT):
            offset = row * SCAN_WIDTH
            value = 0
            any_set = False
            for column in range(SCAN_WIDTH):
                if frame[offset + column]:
                    value |= 1 << (frame_width - 1 - (scan_x + column))
                    any_set = True
            if any_set:
                rows[scan_y + row] = value
        for value in rows:
            out += value.to_bytes(row_bytes, "big")
    return bytes(out)


def _template(handle: str = "synth_account", **kwargs: int):
    return build_watermark_template(handle, bytes(_wordmark(**kwargs)))


def _regions(frames: list[bytearray], *, template=None, duration: float = 30.0):
    return VideoRenderService._watermark_regions_from_mask_bytes(
        _payload(frames),
        template=template if template is not None else _template(),
        duration_seconds=duration,
    )


def _score(mask: bytearray, template=None, *, dx: int = 0, dy: int = 0) -> float:
    """IoU of a synthesised crop mask against the template at its true place."""

    rows = renderer_module._watermark_frame_rows(_payload([mask]), 0)
    return renderer_module._watermark_iou_at(
        rows,
        template if template is not None else _template(),
        renderer_module._WATERMARK_SCAN_X + 100 + dx,
        renderer_module._WATERMARK_SCAN_Y + 100 + dy,
        # Report the true score: the default early exit is relative to the core
        # threshold and would return 0.0 for anything below it.
        minimum=0.0,
    )


def _install(root: Path, handle: str, mask: bytes) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{handle}{renderer_module._WATERMARK_TEMPLATE_SUFFIX}"
    path.write_bytes(encode_watermark_template_pgm(mask))
    return path


def _service(tmp_path: Path, *, template_dir: Path | None = None) -> VideoRenderService:
    settings = Settings(
        mock_mode=True,
        render_output_dir=tmp_path,
        source_watermark_template_dir=(
            template_dir if template_dir is not None else tmp_path / "templates"
        ),
        _env_file=None,
    )
    return VideoRenderService(settings=settings)


# --- the documented tunables -----------------------------------------------


def test_the_documented_tunables_are_what_the_tests_below_assume() -> None:
    """Pin the tunables the literal numbers in this module are chosen against.

    The tests deliberately use literal pixel shifts and frame counts rather than
    deriving them from these constants: a test that reads the constant it is
    meant to police silently follows the constant wherever it goes.
    """

    assert renderer_module._WATERMARK_TEMPLATE_MIN_IOU == 0.60
    assert renderer_module._WATERMARK_TEMPLATE_MAX_FILL_DENSITY == 0.45
    assert renderer_module._WATERMARK_TEMPLATE_SEARCH_RADIUS == 5
    assert renderer_module._WATERMARK_TEMPLATE_MIN_RUN_SECONDS == 0.5
    assert renderer_module._WATERMARK_TEMPLATE_MIN_RUN_FRAMES == 2
    assert renderer_module._WATERMARK_TEMPLATE_MAX_RUN_SECONDS == 8.0
    assert renderer_module._WATERMARK_TEMPLATE_MIN_PIXELS == 300
    assert renderer_module._WATERMARK_TEMPLATE_MAX_PIXELS == 103_680
    assert renderer_module._WATERMARK_TEMPLATE_FADE_IOU == 0.25
    assert renderer_module._WATERMARK_TEMPLATE_MAX_FADE_SECONDS == 2.0
    assert renderer_module._WATERMARK_TEMPLATE_BOUNDARY_PAD_SECONDS == 0.5
    assert SCAN_FPS == 4


def test_the_partial_mark_fixtures_land_in_the_bands_they_are_named_for() -> None:
    """Anchor the fade fixtures, so the growth tests cannot pass vacuously.

    A four-stroke mark has to score between the fade and core thresholds (it is a
    frame the window should grow over) and a two-stroke mark has to fall below
    the fade threshold (it is a frame growth must stop at). If either drifts out
    of its band the growth tests stop testing growth, so pin them here.
    """

    scores = {strokes: _score(_partial_wordmark(strokes)) for strokes in (2, 4)}

    assert scores[2] < renderer_module._WATERMARK_TEMPLATE_FADE_IOU
    assert (
        renderer_module._WATERMARK_TEMPLATE_FADE_IOU
        <= scores[4]
        < renderer_module._WATERMARK_TEMPLATE_MIN_IOU
    )


# --- template file handling ------------------------------------------------


def test_template_pgm_round_trips_through_the_stored_format() -> None:
    mask = bytes(_wordmark())
    assert decode_watermark_template_pgm(encode_watermark_template_pgm(mask)) == mask


def test_template_captured_at_another_resolution_is_rejected() -> None:
    payload = b"P5\n640 480\n255\n" + bytes(640 * 480)
    with pytest.raises(RuntimeError, match="normalised scan geometry"):
        decode_watermark_template_pgm(payload)


def test_template_handle_normalisation_refuses_path_traversal() -> None:
    assert normalize_watermark_template_handle("@EXAMPLE_CREATOR_C") == "example_creator_c"
    for hostile in ("../etc/passwd", "a/b", "", "..", "@", "a b", "\\x00"):
        assert normalize_watermark_template_handle(hostile) is None


def test_a_solid_template_is_refused_because_iou_could_not_reject_a_lit_box() -> None:
    """A dense template would match any saturated rectangle on brightness alone.

    For a window that is lit everywhere, IoU collapses to the template's own fill
    density, so a template denser than the IoU threshold would accept a blank
    white box. Capture refuses those rather than installing a footgun.
    """

    solid = _blank()
    _fill(solid, x=100, y=100, width=100, height=60)
    with pytest.raises(RuntimeError, match="too solid"):
        build_watermark_template("synth_account", bytes(solid))
    assert (
        renderer_module._WATERMARK_TEMPLATE_MAX_FILL_DENSITY
        < renderer_module._WATERMARK_TEMPLATE_MIN_IOU
    )


def test_an_almost_empty_template_is_refused() -> None:
    sparse = _blank()
    _fill(sparse, x=10, y=10, width=5, height=5)
    with pytest.raises(RuntimeError, match="population"):
        build_watermark_template("synth_account", bytes(sparse))


def test_template_geometry_is_the_marks_own_bounding_box() -> None:
    template = _template(x=120, y=90)
    assert (template.x, template.y) == (120, 90)
    assert (template.width, template.height) == (_WORDMARK_WIDTH, _WORDMARK_HEIGHT)
    assert template.population == _WORDMARK_POPULATION
    assert template.fill_density < renderer_module._WATERMARK_TEMPLATE_MAX_FILL_DENSITY


# --- the matching metric ---------------------------------------------------


def test_an_exact_match_is_accepted() -> None:
    frames = [_blank() for _ in range(40)]
    for index in range(20, 24):
        frames[index] = _wordmark()

    regions = _regions(frames)

    assert len(regions) == 1
    # Frames 19 and 24 are blank, so there is no fade to grow over and the window
    # is the core plus the 0.5s boundary pad on each side.
    assert (regions[0].start, regions[0].end) == (
        pytest.approx(4.5),
        pytest.approx(6.25),
    )
    assert regions[0].y_position == (
        renderer_module._WATERMARK_SCAN_Y
        + 100
        - renderer_module._WATERMARK_CLEANUP_TOP_PADDING
    )


def test_the_window_grows_over_the_marks_fade_instead_of_a_fixed_pad() -> None:
    """The repaired window has to reach the fade frames the core excludes.

    Only the fully-drawn frames clear the core threshold, so a window bounded by
    the core alone leaves the mark's ghost visible at both ends.
    """

    frames = [_blank() for _ in range(40)]
    for index in (18, 19):
        frames[index] = _partial_wordmark(4)
    for index in range(20, 24):
        frames[index] = _wordmark()
    for index in (24, 25, 26):
        frames[index] = _partial_wordmark(4)

    regions = _regions(frames)

    assert len(regions) == 1
    # Grown to frames 18..26, then padded by 0.5s: 18/4 - 0.5, 26/4 + 0.5.
    assert (regions[0].start, regions[0].end) == (
        pytest.approx(4.0),
        pytest.approx(7.0),
    )


def test_growth_stops_at_the_first_frame_the_mark_has_left() -> None:
    """Growth ends where the mark does: no shape agreement and nothing lit.

    Frame 18 is empty rather than merely faint. A faint frame still has lit
    pixels in the repair box and is now covered by the presence rule below,
    which is the whole point of that rule - so an empty frame is what actually
    demonstrates growth stopping.
    """

    frames = [_blank() for _ in range(40)]
    frames[17] = _partial_wordmark(4)
    frames[18] = _blank()  # the mark is gone - growth stops before this
    frames[19] = _partial_wordmark(4)
    for index in range(20, 24):
        frames[index] = _wordmark()

    regions = _regions(frames)

    assert len(regions) == 1
    # Growth reaches frame 19 and stops at 18, so frame 17 is never included.
    assert regions[0].start == pytest.approx(19 / SCAN_FPS - 0.5)


def test_growth_covers_an_animated_tail_the_template_cannot_match() -> None:
    """The defect this rule exists for.

    An animated mark's last frames are a different graphic - a cursor bar left
    where the text was - so they score 0.0 against the stored shape and no fade
    threshold can ever reach them. Measured on a real source, the mark stayed
    visible for 0.75s after the repaired window ended. Growth therefore also
    accepts a frame that is still lit inside the box it is about to repair.
    """

    frames = [_blank() for _ in range(40)]
    for index in range(20, 24):
        frames[index] = _wordmark()
    # The erase-out: no longer the wordmark, but still lit in the same place.
    tail = _blank()
    _fill(tail, x=100, y=100, width=6, height=30)
    frames[24] = tail
    frames[25] = tail

    assert _score(tail) < renderer_module._WATERMARK_TEMPLATE_FADE_IOU, (
        "the tail must be unmatchable by shape, or this proves nothing"
    )

    regions = _regions(frames)

    assert len(regions) == 1
    # Frames 24 and 25 are inside the repaired window despite scoring zero.
    assert regions[0].end >= 25 / SCAN_FPS


def test_growth_is_capped_so_a_faint_match_cannot_swallow_the_clip() -> None:
    """A long faint partial match must not drag the window across the footage."""

    frames = [_blank() for _ in range(40)]
    for index in range(4, 20):  # 16 fade frames, well past the 2.0s cap
        frames[index] = _partial_wordmark(4)
    for index in range(20, 24):
        frames[index] = _wordmark()

    regions = _regions(frames)

    assert len(regions) == 1
    # 2.0s at 4fps caps growth at 8 frames, so the window starts at frame 12.
    assert regions[0].start == pytest.approx(12 / SCAN_FPS - 0.5)


def test_growth_can_never_create_a_region_without_a_core() -> None:
    """The load-bearing property of the lower fade threshold.

    Fade scoring sits below what clean footage can reach, so it is only safe
    because it cannot start a region - it only widens one a full-strength core
    already justified. A clip of nothing but fade-level frames must yield
    nothing, however many of them there are.
    """

    frames = [_partial_wordmark(4) for _ in range(40)]

    assert _regions(frames) == ()


def test_an_empty_scan_payload_is_not_a_malformed_one() -> None:
    """A source too short to yield a scan frame is a miss, not a render failure."""

    assert _regions([]) == ()
    with pytest.raises(RuntimeError, match="malformed frames"):
        VideoRenderService._watermark_regions_from_mask_bytes(
            b"\x00" * (FRAME_PIXELS + 7),
            template=_template(),
            duration_seconds=30.0,
        )


def test_a_same_size_different_shape_mask_is_rejected() -> None:
    """The shape has to agree, not just the footprint.

    ``_rotated_wordmark`` occupies the same bounding box with a comparable pixel
    count, which is exactly the case a size-or-position rule cannot tell apart.
    """

    frames = [_rotated_wordmark() for _ in range(20)]

    assert _regions(frames) == ()


def test_a_larger_bright_region_containing_the_template_is_rejected() -> None:
    """The scoreboard case, and the test that proves IoU beats bare overlap.

    A bright rectangle several times the mark's size fully contains it, so bare
    overlap - intersection over the template's own population - scores a perfect
    1.0 and would accept every frame. IoU charges for the lit pixels the mark
    does not explain and collapses to the mark's fill density instead.
    """

    template = _template()
    scoreboard = _blank()
    _fill(scoreboard, x=60, y=60, width=200, height=140)
    frames = [bytearray(scoreboard) for _ in range(20)]

    # Bare overlap would have accepted this frame outright.
    # Bare overlap is intersection / template population: the block contains the
    # whole mark, so that ratio is a perfect 1.0 and would accept every frame.
    rows = renderer_module._watermark_frame_rows(_payload([scoreboard]), 0)
    x = renderer_module._WATERMARK_SCAN_X + 100
    y = renderer_module._WATERMARK_SCAN_Y + 100
    shift = renderer_module.VERTICAL_WIDTH - x - template.width
    mask = (1 << template.width) - 1
    intersection = sum(
        (((rows[y + index] >> shift) & mask) & row_bits).bit_count()
        for index, row_bits in enumerate(template.row_bits)
    )
    assert intersection / template.population == 1.0

    # IoU charges for every lit pixel the mark does not explain.
    assert _score(scoreboard, template) < renderer_module._WATERMARK_TEMPLATE_MIN_IOU
    assert _regions(frames, template=template) == ()


def test_a_fully_lit_scan_crop_is_rejected() -> None:
    frames = [bytearray(b"\x01" * FRAME_PIXELS) for _ in range(20)]

    assert _regions(frames) == ()


def test_positional_tolerance_absorbs_a_nudged_mark() -> None:
    """A mark nudged to the edge of the 5px search window still matches."""

    frames = [_blank() for _ in range(20)]
    for index in range(6, 10):
        frames[index] = _wordmark(x=105, y=105)

    regions = _regions(frames)

    assert len(regions) == 1
    # The cleanup box follows the match, not the stored position.
    assert regions[0].y_position == (
        renderer_module._WATERMARK_SCAN_Y
        + 105
        - renderer_module._WATERMARK_CLEANUP_TOP_PADDING
    )


def test_a_mark_far_from_where_it_was_captured_is_still_found() -> None:
    """The whole point of the whole-frame scan.

    Detection used to search 5px around the template's captured position. The
    same creator places the same wordmark 160px apart between uploads, so real
    marks went undetected - the miss this replaced. The mark is now found
    wherever it is, and the repaired box follows it rather than staying where
    the template happened to be captured.
    """

    frames = [_blank() for _ in range(20)]
    for index in range(6, 12):
        frames[index] = _wordmark(x=40, y=200)

    regions = _regions(frames)

    assert len(regions) == 1
    # The box tracks the mark's real position, not the template's stored one.
    expected_x = renderer_module._WATERMARK_SCAN_X + 40
    expected_y = renderer_module._WATERMARK_SCAN_Y + 200
    side_padding = renderer_module._WATERMARK_CLEANUP_SIDE_PADDING
    assert abs(regions[0].x_position - (expected_x - side_padding)) <= 5
    assert abs(regions[0].y_position - (expected_y - 35)) <= 5


def test_a_shape_that_is_not_the_mark_is_still_rejected_anywhere() -> None:
    """Position independence must not become shape independence."""

    frames = [_rotated_wordmark(x=40, y=200) for _ in range(20)]

    assert _regions(frames) == ()


# --- the temporal rule -----------------------------------------------------


def test_a_single_matching_frame_never_becomes_a_region() -> None:
    """One frame is a coincidence, not a mark: it must not license an edit."""

    frames = [_blank() for _ in range(20)]
    frames[9] = _wordmark()

    assert _regions(frames) == ()


def test_matches_scattered_across_the_scan_never_become_a_region() -> None:
    frames = [_blank() for _ in range(20)]
    for index in (4, 6, 8, 10, 12):
        frames[index] = _wordmark()

    assert _regions(frames) == ()


def test_a_run_at_exactly_the_minimum_length_is_accepted() -> None:
    """Three consecutive frames - 0.75s at the scan rate - is the shortest mark."""

    frames = [_blank() for _ in range(20)]
    for index in (6, 7, 8):
        frames[index] = _wordmark()

    assert len(_regions(frames)) == 1


def test_a_run_one_frame_short_of_the_minimum_is_rejected() -> None:
    frames = [_blank() for _ in range(20)]
    for index in (6, 7):
        frames[index] = _wordmark()

    assert _regions(frames) == ()


def test_a_permanently_composited_mark_is_left_alone() -> None:
    """Beyond the run bound the mark is part of the clip, not something to excise.

    40 consecutive scan frames is 9.75s, past the 8.0s bound.
    """

    frames = [_wordmark() for _ in range(40)]

    assert _regions(frames, duration=10.0) == ()


def test_two_separate_appearances_produce_two_windows() -> None:
    frames = [_blank() for _ in range(60)]
    for index in list(range(4, 8)) + list(range(40, 44)):
        frames[index] = _wordmark()

    regions = _regions(frames, duration=15.0)

    assert len(regions) == 2
    assert regions[0].end < regions[1].start


def test_malformed_detector_output_is_an_error_not_a_silent_pass() -> None:
    with pytest.raises(RuntimeError, match="malformed frames"):
        VideoRenderService._watermark_regions_from_mask_bytes(
            b"\x00" * (FRAME_PIXELS + 3),
            template=_template(),
            duration_seconds=10.0,
        )


# --- installation and fail-closed behaviour --------------------------------


@pytest.mark.asyncio
async def test_no_template_for_the_account_yields_no_regions_without_scanning(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unconfigured account is never scanned, so it can never be edited."""

    spawned: list[list[str]] = []

    async def fake_spawn(command, **_kwargs):  # pragma: no cover - must not run
        spawned.append(list(command))
        raise AssertionError("detector scanned a source with no installed template")

    monkeypatch.setattr(renderer_module, "spawn_process", fake_spawn)
    service = _service(tmp_path)

    regions = await service._detect_source_watermark_regions(
        tmp_path / "source.mp4",
        source_account="nobody_here",
        duration_seconds=40.0,
    )

    assert regions == ()
    assert spawned == []
    await service.aclose()


@pytest.mark.asyncio
async def test_a_template_for_a_different_account_is_not_borrowed(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "templates"
    _install(root, "someone_else", bytes(_wordmark()))

    async def fake_spawn(command, **_kwargs):  # pragma: no cover - must not run
        raise AssertionError("a template was borrowed across accounts")

    monkeypatch.setattr(renderer_module, "spawn_process", fake_spawn)
    service = _service(tmp_path, template_dir=root)

    assert (
        await service._detect_source_watermark_regions(
            tmp_path / "source.mp4",
            source_account="example_creator_c",
            duration_seconds=40.0,
        )
        == ()
    )
    await service.aclose()


def test_an_escaping_template_symlink_is_treated_as_absent(tmp_path) -> None:
    root = tmp_path / "templates"
    root.mkdir()
    outside = tmp_path / "outside.pgm"
    outside.write_bytes(encode_watermark_template_pgm(bytes(_wordmark())))
    (root / f"example_creator_c{renderer_module._WATERMARK_TEMPLATE_SUFFIX}").symlink_to(outside)

    service = _service(tmp_path, template_dir=root)

    assert service._watermark_template_paths("example_creator_c") == ()
    assert service._load_watermark_templates("example_creator_c") == ()


def test_an_installed_template_loads_with_its_captured_geometry(tmp_path) -> None:
    root = tmp_path / "templates"
    _install(root, "example_creator_c", bytes(_wordmark(x=140, y=80)))

    templates = _service(tmp_path, template_dir=root)._load_watermark_templates(
        "@EXAMPLE_CREATOR_C"
    )

    assert len(templates) == 1
    template = templates[0]
    assert (template.account, template.x, template.y) == ("example_creator_c", 140, 80)


def _install_variant(root: Path, handle: str, variant: str, mask: bytes) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{handle}@{variant}{renderer_module._WATERMARK_TEMPLATE_SUFFIX}"
    path.write_bytes(encode_watermark_template_pgm(mask))
    return path


def test_every_variant_of_an_account_is_loaded(tmp_path) -> None:
    """One creator can stamp more than one mark.

    Measured on the reference creator: their YouTube uploads carry a two-line
    wordmark with a coloured bar while the same account's TikTok uploads carry a
    single-line variant. Different shapes, so one mask cannot match both.
    """

    root = tmp_path / "templates"
    _install(root, "example_creator_c", bytes(_wordmark(x=100, y=100)))
    _install_variant(root, "example_creator_c", "tiktok", bytes(_wordmark(x=150, y=60)))

    templates = _service(tmp_path, template_dir=root)._load_watermark_templates(
        "example_creator_c"
    )

    assert len(templates) == 2
    assert {(t.x, t.y) for t in templates} == {(100, 100), (150, 60)}


def test_a_variant_belonging_to_another_account_is_not_loaded(tmp_path) -> None:
    """The handle must match exactly, prefix or not.

    "@" cannot occur in a normalised handle, which is why it is the separator: it
    keeps 'example_creator_d@tiktok' from ever being read as a template for 'example_creator_c'.
    """

    root = tmp_path / "templates"
    _install_variant(root, "example_creator_d", "tiktok", bytes(_wordmark()))
    _install(root, "someone_else", bytes(_wordmark()))

    service = _service(tmp_path, template_dir=root)

    assert service._load_watermark_templates("example_creator_c") == ()
    assert len(service._load_watermark_templates("example_creator_d")) == 1


def test_a_second_variant_finds_a_mark_the_first_one_misses(tmp_path) -> None:
    """The point of variants: each is matched on its own merits.

    The scan is decoded once and every installed variant is matched over it, so a
    clip carrying only the second variant is still detected.
    """

    root = tmp_path / "templates"
    primary = _wordmark(x=100, y=100)
    other = _rotated_wordmark(x=160, y=60)
    _install(root, "example_creator_c", bytes(primary))

    frames = [_blank() for _ in range(30)]
    for index in range(10, 15):
        frames[index] = other

    service = _service(tmp_path, template_dir=root)
    payload = _payload(frames)

    only_primary = VideoRenderService._watermark_regions_for_templates(
        payload,
        templates=service._load_watermark_templates("example_creator_c"),
        duration_seconds=30.0,
    )
    assert only_primary == ()

    _install_variant(root, "example_creator_c", "tiktok", bytes(other))
    with_variant = VideoRenderService._watermark_regions_for_templates(
        payload,
        templates=service._load_watermark_templates("example_creator_c"),
        duration_seconds=30.0,
    )
    assert len(with_variant) == 1


def test_one_variant_behaves_exactly_like_a_single_template(tmp_path) -> None:
    """Adding the multi-variant path must not shift single-template behaviour."""

    frames = [_blank() for _ in range(30)]
    for index in range(10, 14):
        frames[index] = _wordmark()
    payload = _payload(frames)
    template = _template()

    assert VideoRenderService._watermark_regions_for_templates(
        payload, templates=(template,), duration_seconds=30.0
    ) == VideoRenderService._watermark_regions_from_mask_bytes(
        payload, template=template, duration_seconds=30.0
    )


def test_a_corrupt_installed_template_fails_loudly(tmp_path) -> None:
    root = tmp_path / "templates"
    root.mkdir()
    (root / f"example_creator_c{renderer_module._WATERMARK_TEMPLATE_SUFFIX}").write_bytes(
        b"P5\n330 260\n255\n" + bytes(10)
    )

    with pytest.raises(RuntimeError, match="truncated"):
        _service(tmp_path, template_dir=root)._load_watermark_templates("example_creator_c")


# --- end to end over real ffmpeg-synthesised video -------------------------


def _require_ffmpeg() -> None:
    if shutil.which("ffmpeg") is None:
        pytest.skip("FFmpeg is not installed")


def _encode(command: list[str]) -> None:
    completed = subprocess.run(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if completed.returncode != 0:  # pragma: no cover - surfaces a broken fixture
        raise AssertionError(completed.stderr.decode("utf-8", "replace"))


_SCAN_X = renderer_module._WATERMARK_SCAN_X
_SCAN_Y = renderer_module._WATERMARK_SCAN_Y
#: A slow diagonal pan over a large textured source.
_PAN = "crop=1080:1920:'min(320,20*t)':'min(280,18*t)'"
#: The same pan, graded down until nothing in it clears either mask channel, so
#: whatever a fixture draws afterwards is the only lit content. Fixtures that
#: need to be captured from use this, which keeps their assertions exact.
_DARK_PAN = f"eq=brightness=-0.45:saturation=0.25,{_PAN}"


def _mark_boxes(*, enable: str | None = None) -> str:
    """drawbox filters painting ``_wordmark`` at (100, 100) of the scan crop."""

    left = _SCAN_X + 100
    top = _SCAN_Y + 100
    gate = f":enable='{enable}'" if enable else ""
    boxes = [
        f"drawbox=x={left + delta_x}:y={top + delta_y}:w=4:h={height}"
        f":color=white:t=fill{gate}"
        for delta_x, delta_y, height in _WORDMARK_STROKES
    ]
    boxes.append(
        f"drawbox=x={left}:y={top + 38}:w={_WORDMARK_WIDTH}:h=3"
        f":color=white:t=fill{gate}"
    )
    return ",".join(boxes)


def _encode_lavfi(path: Path, *, duration: float, filters: str) -> None:
    _encode(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size=1400x2200:rate=30:duration={duration:g}",
            "-vf",
            filters,
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "16",
            "-pix_fmt",
            "yuv420p",
            "-an",
            str(path),
        ]
    )


def _synth_marked_clip(
    path: Path,
    *,
    duration: float,
    mark_from: float,
    mark_to: float,
) -> None:
    """A panning clip with the synthetic mark burned in for a bounded window.

    The background is graded below both mask channels, so a template captured
    from this clip is exactly ``_wordmark`` and the timing assertions are exact.
    """

    _encode_lavfi(
        path,
        duration=duration,
        filters=(
            f"{_DARK_PAN},"
            f"{_mark_boxes(enable=f'between(t,{mark_from:g},{mark_to:g})')}"
        ),
    )


def _synth_furniture_clip(path: Path, *, duration: float) -> None:
    """A panning clip full of bright moving detail plus permanent furniture.

    Nothing is graded away here: the pan drags a full-contrast textured source
    through the scan crop, and two bright blocks sit in it for the whole clip.
    Moving bright detail plus a persistent bright rectangle is the exact
    combination that made both previous shape-agnostic detectors fire on footage
    that needed no repair.
    """

    _encode_lavfi(
        path,
        duration=duration,
        filters=(
            f"{_PAN},"
            f"drawbox=x={_SCAN_X + 20}:y={_SCAN_Y + 60}:w=280:h=90"
            ":color=white:t=fill,"
            f"drawbox=x={_SCAN_X + 40}:y={_SCAN_Y + 180}:w=240:h=40"
            ":color=white:t=fill"
        ),
    )


def _synth_transient_graphic_clip(
    path: Path,
    *,
    duration: float,
    graphic_from: float,
    graphic_to: float,
) -> None:
    """A clip where a large bright graphic appears only briefly.

    This is the case the run bound cannot rescue: a stats card or replay wipe that
    behaves exactly like a mark in time, and differs only in shape. It fully
    contains where the mark would sit, so bare overlap would score it perfectly.
    """

    enable = f":enable='between(t,{graphic_from:g},{graphic_to:g})'"
    _encode_lavfi(
        path,
        duration=duration,
        filters=(
            f"{_DARK_PAN},"
            f"drawbox=x={_SCAN_X + 60}:y={_SCAN_Y + 60}:w=200:h=140"
            f":color=white:t=fill{enable}"
        ),
    )


def _synth_foreign_clip(path: Path, *, duration: float) -> None:
    """Another creator's permanent graphic: same crop, different shape."""

    _encode_lavfi(
        path,
        duration=duration,
        filters=(
            f"{_DARK_PAN},"
            f"drawbox=x={_SCAN_X + 96}:y={_SCAN_Y + 96}:w=8:h=44"
            ":color=white:t=fill,"
            f"drawbox=x={_SCAN_X + 128}:y={_SCAN_Y + 96}:w=8:h=44"
            ":color=white:t=fill,"
            f"drawbox=x={_SCAN_X + 96}:y={_SCAN_Y + 132}:w=90:h=8"
            ":color=white:t=fill"
        ),
    )


def _capture_template_from(clip: Path, *, timestamp: float) -> bytes:
    """Capture a scan-crop mask through the production prefilter.

    This is the same filter, crop and normalised fit the detector runs, which is
    what makes capture and matching pixel-consistent by construction.
    """

    completed = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            f"{timestamp:.3f}",
            "-i",
            str(clip),
            "-vf",
            renderer_module._watermark_mask_filter(fit_vertical=True),
            "-an",
            "-frames:v",
            "1",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "gray",
            "pipe:1",
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr.decode("utf-8", "replace")
    payload = completed.stdout[:FRAME_PIXELS]
    assert len(payload) == FRAME_PIXELS
    return payload.translate(renderer_module._WATERMARK_MASK_TABLE)


def test_synthesised_mark_is_detected_end_to_end(tmp_path) -> None:
    _require_ffmpeg()
    clip = tmp_path / "marked.mp4"
    _synth_marked_clip(clip, duration=16.0, mark_from=5.0, mark_to=9.0)
    root = tmp_path / "templates"
    _install(root, "synth_account", _capture_template_from(clip, timestamp=7.0))
    service = _service(tmp_path, template_dir=root)

    regions = asyncio.run(
        service._detect_source_watermark_regions(
            clip,
            source_account="synth_account",
            duration_seconds=16.0,
        )
    )
    asyncio.run(service.aclose())

    assert len(regions) == 1
    # The window brackets the synthesised appearance and does not swallow the clip.
    assert regions[0].start <= 5.0
    assert regions[0].end >= 9.0
    assert regions[0].start > 0.0
    assert regions[0].end < 16.0


def test_panning_furniture_without_a_matching_template_yields_no_regions(
    tmp_path,
) -> None:
    """The regression the previous two detectors failed: clean footage stays clean."""

    _require_ffmpeg()
    marked = tmp_path / "marked.mp4"
    _synth_marked_clip(marked, duration=10.0, mark_from=3.0, mark_to=6.0)
    root = tmp_path / "templates"
    _install(root, "synth_account", _capture_template_from(marked, timestamp=4.5))

    furniture = tmp_path / "furniture.mp4"
    _synth_furniture_clip(furniture, duration=18.0)
    service = _service(tmp_path, template_dir=root)

    regions = asyncio.run(
        service._detect_source_watermark_regions(
            furniture,
            source_account="synth_account",
            duration_seconds=18.0,
        )
    )
    asyncio.run(service.aclose())

    assert regions == ()


def test_a_transient_bright_graphic_is_not_mistaken_for_the_mark(tmp_path) -> None:
    """A brief bright card behaves like a mark in time and differs only in shape."""

    _require_ffmpeg()
    marked = tmp_path / "marked.mp4"
    _synth_marked_clip(marked, duration=10.0, mark_from=3.0, mark_to=6.0)
    root = tmp_path / "templates"
    _install(root, "synth_account", _capture_template_from(marked, timestamp=4.5))

    card = tmp_path / "card.mp4"
    _synth_transient_graphic_clip(card, duration=14.0, graphic_from=4.0, graphic_to=8.0)
    service = _service(tmp_path, template_dir=root)

    regions = asyncio.run(
        service._detect_source_watermark_regions(
            card,
            source_account="synth_account",
            duration_seconds=14.0,
        )
    )
    asyncio.run(service.aclose())

    assert regions == ()


def test_a_foreign_clip_never_matches_another_creators_template(tmp_path) -> None:
    """A template only matches its own mark, so a foreign upload is untouched."""

    _require_ffmpeg()
    marked = tmp_path / "marked.mp4"
    _synth_marked_clip(marked, duration=10.0, mark_from=3.0, mark_to=6.0)
    root = tmp_path / "templates"
    _install(root, "synth_account", _capture_template_from(marked, timestamp=4.5))

    foreign = tmp_path / "foreign.mp4"
    _synth_foreign_clip(foreign, duration=12.0)
    service = _service(tmp_path, template_dir=root)

    regions = asyncio.run(
        service._detect_source_watermark_regions(
            foreign,
            source_account="synth_account",
            duration_seconds=12.0,
        )
    )
    asyncio.run(service.aclose())

    assert regions == ()


def test_a_flooded_window_scores_exactly_the_template_density() -> None:
    """The density guard is the anti-flood property, and this is why.

    For a window lit in every pixel, intersection is the whole template and the
    union is the whole bounding box, so IoU reduces to the template's own fill
    density. Rejecting templates above _WATERMARK_TEMPLATE_MAX_FILL_DENSITY is
    therefore exactly what keeps a saturated rectangle - a white wall, a bright
    court, a blown-out replay - from clearing _WATERMARK_TEMPLATE_MIN_IOU on
    brightness alone. The pixel ceiling is a compute bound and carries none of
    this weight, so it can move without weakening the guarantee.
    """

    template = _template()
    density = template.fill_density
    assert density < renderer_module._WATERMARK_TEMPLATE_MAX_FILL_DENSITY

    # Light every pixel of the frame, the worst case a scan can present.
    flooded = [(1 << renderer_module.VERTICAL_WIDTH) - 1] * renderer_module.VERTICAL_HEIGHT
    score = renderer_module._watermark_iou_at(
        flooded, template, template.x, template.y, minimum=0.0
    )

    assert score == pytest.approx(density, abs=1e-9)
    assert score < renderer_module._WATERMARK_TEMPLATE_MIN_IOU

    # The guard leaves real margin rather than only just holding.
    assert (
        renderer_module._WATERMARK_TEMPLATE_MAX_FILL_DENSITY
        < renderer_module._WATERMARK_TEMPLATE_MIN_IOU
    )


def test_the_template_pixel_ceiling_admits_a_centre_frame_wordmark() -> None:
    """A large centre wordmark is a normal mark, not a failed capture.

    example_creator_l types its handle across the middle of frame at roughly 40,000
    lit pixels. The previous ceiling was sized for the 330x260 bottom crop and
    rejected it outright, which left that account's mark shipping visible.
    """

    assert renderer_module._WATERMARK_TEMPLATE_MAX_PIXELS >= 40_000
    # Still a small fraction of the frame: a template cannot swallow a scene.
    frame = renderer_module.VERTICAL_WIDTH * renderer_module.VERTICAL_HEIGHT
    assert renderer_module._WATERMARK_TEMPLATE_MAX_PIXELS <= frame // 10


def _run_regions(scores: list[float]):
    """Apply just the temporal rules to a hand-built score series."""

    return VideoRenderService._watermark_regions_from_scores(
        scores,
        presence=[0] * len(scores),
        duration_seconds=len(scores) / renderer_module._WATERMARK_SCAN_FPS,
        x_position=400,
        y_position=1400,
        template=_template(),
    )


def test_one_near_perfect_frame_counts_as_much_as_a_short_run() -> None:
    """A mark fully drawn for a single frame still has to be repaired.

    example_creator_l and example_creator_m type their handles out and start erasing inside
    half a second, so each is fully drawn for exactly one scan frame. The run
    rule exists to reject one lucky frame, but a near-perfect match is not luck
    - it is a stronger claim than two frames scraping the ordinary bar.
    """

    solo = renderer_module._WATERMARK_TEMPLATE_SOLO_IOU
    ordinary = renderer_module._WATERMARK_TEMPLATE_MIN_IOU
    assert solo > ordinary

    # One frame at the ordinary bar is still not enough on its own.
    weak = [0.0] * 6 + [ordinary + 0.01] + [0.0] * 6
    assert _run_regions(weak) == []

    # The same lone frame, matching almost exactly, is.
    strong = [0.0] * 6 + [0.99] + [0.0] * 6
    assert len(_run_regions(strong)) == 1

    # And the ordinary two-frame run still qualifies without needing the bar.
    paired = [0.0] * 6 + [ordinary + 0.01, ordinary + 0.01] + [0.0] * 6
    assert len(_run_regions(paired)) == 1


def test_the_solo_bar_sits_above_what_clean_footage_reaches() -> None:
    """Measured on the negatives in the detection gate.

    The highest IoU reached over the clip/template pairs that were scored, at
    the home window the solo rule fires in, was 0.346 (N2_4 against example_creator_l).
    Real marks peak at 0.998-1.000 on their own clips, so the bar sits in a
    0.65-wide gap rather than being finely balanced against either side.

    The set was eight clips and one of them, N3_1, is byte-identical to a
    example_creator_m post, so it carries that mark and is not clean footage. It was
    only ever scored against example_creator_c and example_creator_e, whose marks it
    genuinely does not carry, so it did not inflate the 0.346 - but the gap
    rests on seven clean clips, not eight, and the set needs rebuilding before
    this bar is re-derived from it.
    """

    assert renderer_module._WATERMARK_TEMPLATE_SOLO_IOU >= 0.80
    assert renderer_module._WATERMARK_TEMPLATE_SOLO_IOU < 1.0


def test_a_window_offset_keeps_the_detected_geometry() -> None:
    """Shifting a region back to source time must not resize it.

    The scan runs against a narrowed window on long sources and on the
    timeout retry, then adds the window offset back. That rebuild used to
    carry only the timing, so x/width/height silently fell back to the
    dataclass defaults - the legacy fixed crop - and the repair box jumped
    to wherever that crop happens to be instead of where the mark is.
    """

    detected = renderer_module._WatermarkCleanupRegion(
        start=1.0,
        end=4.0,
        y_position=1453,
        x_position=422,
        width=233,
        height=113,
    )

    shifted = renderer_module.VideoRenderService._shift_watermark_regions(
        (detected,),
        window_start=10.0,
    )

    assert len(shifted) == 1
    moved = shifted[0]
    assert (moved.start, moved.end) == (11.0, 14.0)
    assert moved.x_position == detected.x_position
    assert moved.width == detected.width
    assert moved.height == detected.height
    assert moved.y_position == detected.y_position


def test_learned_intervals_widen_the_timing_without_moving_the_box() -> None:
    """A reviewer-reported span extends when a region is repaired, not where."""

    detected = renderer_module._WatermarkCleanupRegion(
        start=12.25,
        end=15.25,
        y_position=1453,
        x_position=422,
        width=233,
        height=113,
    )

    extended = (
        renderer_module.VideoRenderService._extend_detected_regions_with_learned_intervals(
            (detected,),
            ((12.0, 16.5),),
            duration_seconds=30.0,
        )
    )

    assert len(extended) == 1
    widened = extended[0]
    assert widened.start <= 12.25 and widened.end >= 16.5
    assert widened.x_position == detected.x_position
    assert widened.width == detected.width
    assert widened.height == detected.height


# --- the footprint over time ------------------------------------------------


def _area(rows) -> int:
    return sum(sum(row) for row in rows)


def _timeline_frames() -> list[bytearray]:
    """An animated mark: typed in, held, then gone but for a trailing bar.

    The tail deliberately sits past the wordmark and scores nothing against the
    stored shape, so a footprint that follows the template alone would repair
    the wordmark's whole former extent on frames where only the bar is lit.
    """

    frames = [_blank() for _ in range(40)]
    frames[18] = _partial_wordmark(3)
    frames[19] = _partial_wordmark(6)
    for index in range(20, 26):
        frames[index] = _wordmark()
    tail = _blank()
    _fill(tail, x=100 + _WORDMARK_WIDTH + 6, y=100, width=6, height=30)
    frames[26] = tail
    frames[27] = tail
    return frames


def test_the_footprint_shrinks_on_the_frames_the_mark_has_left() -> None:
    """The defect this exists for.

    The union of a mark's whole window applied to every frame of it inpaints
    the mark's entire former extent long after it has gone, and inpainting a
    region with nothing in it still visibly alters the footage. Each slice
    therefore carries what the mark covered during that slice.
    """

    regions = _regions(_timeline_frames())

    assert len(regions) == 1
    region = regions[0]
    assert region.footprint is not None
    assert region.footprint_timeline is not None

    union = _area(region.footprint)
    drawn = [
        span for span in region.footprint_timeline
        if span.start <= 21 / SCAN_FPS < span.end
    ]
    tail = [
        span for span in region.footprint_timeline
        if span.start <= 27 / SCAN_FPS < span.end
    ]
    assert len(drawn) == 1 and len(tail) == 1

    # While the mark is fully drawn the slice is nearly the whole union - it
    # lacks only the trailing bar, which is not lit yet. Once the wordmark has
    # gone and only that bar is left, the slice is a small fraction of it.
    assert _area(drawn[0].rows) > 0.85 * union
    assert _area(tail[0].rows) < union / 3


def test_no_slice_repairs_more_than_the_union_it_came_from() -> None:
    """The union is the bound, so the timeline can only ever repair less.

    This is what makes the change safe to reason about: whatever the slicing
    does, it cannot paint a pixel the previous behaviour would have left alone.
    """

    region = _regions(_timeline_frames())[0]
    assert region.footprint is not None and region.footprint_timeline is not None

    for span in region.footprint_timeline:
        for row_index, row in enumerate(span.rows):
            for column, value in enumerate(row):
                assert not value or region.footprint[row_index][column], (
                    "a slice covered a pixel outside the union"
                )


def test_the_union_is_exactly_what_the_slices_cover() -> None:
    """No pixel is repaired at some moment and yet missing from the bound."""

    region = _regions(_timeline_frames())[0]
    assert region.footprint is not None and region.footprint_timeline is not None

    covered = [
        bytearray(region.width) for _ in range(region.height)
    ]
    for span in region.footprint_timeline:
        for row_index, row in enumerate(span.rows):
            for column, value in enumerate(row):
                if value:
                    covered[row_index][column] = 1
    assert tuple(bytes(row) for row in covered) == region.footprint


def test_the_timeline_tiles_its_window_without_gaps() -> None:
    """A gap would leave frames with no instruction at all.

    The slices are the only thing telling VSR what to repair once the crop has
    been cleared, so a moment falling between two of them would be a hole
    rather than a decision.
    """

    region = _regions(_timeline_frames())[0]
    assert region.footprint_timeline is not None

    assert region.footprint_timeline[0].start == pytest.approx(region.start)
    assert region.footprint_timeline[-1].end == pytest.approx(region.end)
    for previous, following in zip(
        region.footprint_timeline, region.footprint_timeline[1:]
    ):
        assert following.start == pytest.approx(previous.end)
        assert previous.end > previous.start


def test_a_window_offset_moves_the_timeline_with_it() -> None:
    """Shifting a region to source time has to shift what happens when.

    The scan reports window-relative timing, so a narrowed scan adds its offset
    back. A timeline left behind would describe the right shapes at the wrong
    moments, which is worse than no timeline at all.
    """

    rows = (bytes([1, 1]), bytes([1, 1]))
    detected = renderer_module._WatermarkCleanupRegion(
        start=1.0,
        end=3.0,
        y_position=1453,
        x_position=422,
        width=2,
        height=2,
        footprint=rows,
        footprint_timeline=(
            renderer_module.FootprintSpan(start=1.0, end=2.0, rows=rows),
            renderer_module.FootprintSpan(start=2.0, end=3.0, rows=rows),
        ),
    )

    moved = renderer_module.VideoRenderService._shift_watermark_regions(
        (detected,), window_start=10.0
    )[0]

    assert (moved.start, moved.end) == (11.0, 13.0)
    assert moved.footprint_timeline is not None
    assert [(span.start, span.end) for span in moved.footprint_timeline] == [
        (11.0, 12.0),
        (12.0, 13.0),
    ]


def test_a_learned_interval_stretches_the_timeline_over_the_new_window() -> None:
    """A widened window must stay tiled, so its edge slices reach the new edges.

    Holding the outermost shape over the added time is the same reading the
    boundary pad already takes: a mark just outside the window looks like it
    does at the edge of it.
    """

    rows = (bytes([1, 1]), bytes([1, 1]))
    detected = renderer_module._WatermarkCleanupRegion(
        start=12.25,
        end=15.25,
        y_position=1453,
        x_position=422,
        width=2,
        height=2,
        footprint=rows,
        footprint_timeline=(
            renderer_module.FootprintSpan(start=12.25, end=13.75, rows=rows),
            renderer_module.FootprintSpan(start=13.75, end=15.25, rows=rows),
        ),
    )

    widened = (
        renderer_module.VideoRenderService._extend_detected_regions_with_learned_intervals(
            (detected,), ((12.0, 16.5),), duration_seconds=30.0
        )
    )[0]

    assert widened.footprint_timeline is not None
    assert widened.footprint_timeline[0].start == pytest.approx(widened.start)
    assert widened.footprint_timeline[-1].end == pytest.approx(widened.end)


def test_a_region_that_falls_back_to_its_box_carries_no_timeline() -> None:
    """No shape means "repair everything here", and a timeline would deny it.

    The fallback exists for every uncertain case, and it has to stay a single
    decision: a region with no footprint must not acquire one through slices.
    """

    flooded = [_blank() for _ in range(30)]
    for index in range(30):
        _fill(flooded[index], x=0, y=0, width=SCAN_WIDTH, height=SCAN_HEIGHT)
    for index in range(20, 24):
        flooded[index] = _wordmark()

    for region in _regions(flooded):
        assert (region.footprint is None) == (region.footprint_timeline is None)
# --- removing a mark by framing instead of repair ---------------------------
#
# Ranked below moving the edit window, which costs nothing at all, and above
# repairing, which invents pixels. A mark sitting in a sliver at one edge can be
# framed out: those pixels are simply not in the delivered video, so there is no
# fill to judge and nothing for a verifier to catch. Measured on the reference
# source the mark sat in the bottom 15.7% of the frame, alongside the broadcast
# scoreboard that a repair had to work to preserve.


def _region_at(x: int, y: int, width: int, height: int):
    return renderer_module._WatermarkCleanupRegion(
        start=1.0, end=2.0, x_position=x, y_position=y, width=width, height=height
    )


def test_a_mark_in_a_bottom_sliver_is_framed_out() -> None:
    mark = _region_at(394, 1213, 289, 113)

    crop = renderer_module.frame_crop_clearing(
        (mark,), source_width=1080, source_height=1440, max_share=0.2
    )

    assert crop is not None
    x, y, width, height = crop
    assert (x, y, width) == (0, 0, 1080)
    assert height <= 1213, "the crop must end above the mark"
    assert height >= 1440 * 0.8, "and take no more than it was allowed"


def test_a_mark_at_the_top_is_framed_out_from_that_side() -> None:
    mark = _region_at(400, 20, 200, 90)

    crop = renderer_module.frame_crop_clearing(
        (mark,), source_width=1080, source_height=1440, max_share=0.2
    )

    assert crop is not None
    x, y, width, height = crop
    assert y >= 110, "the crop must start below the mark"
    assert (x, width) == (0, 1080)


def test_a_mark_in_the_middle_cannot_be_framed_out() -> None:
    """Then repair is the only option left, and it is why the gate exists."""

    mark = _region_at(400, 700, 289, 113)

    assert (
        renderer_module.frame_crop_clearing(
            (mark,), source_width=1080, source_height=1440, max_share=0.2
        )
        is None
    )


def test_a_mark_too_big_to_afford_is_not_framed_out() -> None:
    """Cropping half the frame away is a worse edit than a visible repair."""

    mark = _region_at(0, 500, 1080, 940)

    assert (
        renderer_module.frame_crop_clearing(
            (mark,), source_width=1080, source_height=1440, max_share=0.2
        )
        is None
    )


def test_every_detected_mark_has_to_clear_the_same_crop() -> None:
    """Two marks at opposite edges cannot both be framed out by one crop."""

    top = _region_at(400, 20, 200, 90)
    bottom = _region_at(394, 1213, 289, 113)

    assert (
        renderer_module.frame_crop_clearing(
            (top, bottom), source_width=1080, source_height=1440, max_share=0.2
        )
        is None
    )


def test_two_marks_at_the_same_edge_are_framed_out_together() -> None:
    first = _region_at(100, 1250, 200, 90)
    second = _region_at(600, 1300, 200, 100)

    crop = renderer_module.frame_crop_clearing(
        (first, second), source_width=1080, source_height=1440, max_share=0.2
    )

    assert crop is not None
    assert crop[3] <= 1250, "the crop must clear the higher of the two"


def test_no_marks_means_no_crop() -> None:
    assert (
        renderer_module.frame_crop_clearing(
            (), source_width=1080, source_height=1440, max_share=0.2
        )
        is None
    )


def test_the_crop_is_even_sided_so_the_encoder_never_has_to_adjust() -> None:
    """H.264 needs even dimensions and quietly rounded a 1213px crop to 1212.

    It happened to round the safe way. Rounding the other way would have left a
    row of the mark in frame, and nothing downstream would have looked: the
    detector is not run again after the crop. Rounding belongs here, toward the
    mark, where it can be reasoned about.
    """

    mark = _region_at(394, 1213, 289, 113)

    crop = renderer_module.frame_crop_clearing(
        (mark,), source_width=1080, source_height=1440, max_share=0.2
    )

    assert crop is not None
    x, y, width, height = crop
    assert width % 2 == 0 and height % 2 == 0
    assert x % 2 == 0 and y % 2 == 0
    assert y + height <= 1213, "rounding must never reach back into the mark"


def test_an_odd_offset_crop_rounds_away_from_the_mark() -> None:
    """A mark at the top leaves an odd origin; it must move down, not up."""

    mark = _region_at(400, 20, 200, 91)  # ends at y=111, odd

    crop = renderer_module.frame_crop_clearing(
        (mark,), source_width=1080, source_height=1440, max_share=0.2
    )

    assert crop is not None
    x, y, width, height = crop
    assert y % 2 == 0 and height % 2 == 0
    assert y >= 111, "the crop must still start below the mark"


def test_persistent_pass_reads_temporal_minimum_instead_of_brightness() -> None:
    persistent = renderer_module._watermark_mask_filter(
        fit_vertical=True,
        whole_frame=True,
        persist_radius=24,
    )
    animated = renderer_module._watermark_mask_filter(
        fit_vertical=True,
        whole_frame=True,
    )

    assert "tmedian=radius=24:percentile=0" in persistent
    assert "cb(X,Y)" not in persistent
    assert str(renderer_module._WATERMARK_PERSIST_LUMA_MIN) in persistent
    assert "tmedian" not in animated


def test_local_contrast_is_an_explicit_polarity_independent_detector() -> None:
    normal = renderer_module._watermark_mask_filter(
        fit_vertical=True,
        whole_frame=True,
    )
    contrast = renderer_module._watermark_mask_filter(
        fit_vertical=True,
        whole_frame=True,
        local_contrast=True,
    )

    assert "boxblur=" not in normal
    assert "blend=all_expr='if(gt(abs(A-B)" not in normal
    assert "boxblur=" in contrast
    assert "blend=all_expr='if(gt(abs(A-B)" in contrast
    assert str(renderer_module._WATERMARK_CONTRAST_MIN) in contrast


def test_local_contrast_variants_are_loaded_only_for_the_exact_account(
    tmp_path: Path,
) -> None:
    template_dir = tmp_path / "templates"
    template_dir.mkdir()
    own = template_dir / f"creator@dim{renderer_module._WATERMARK_CONTRAST_SUFFIX}"
    other = template_dir / f"other@dim{renderer_module._WATERMARK_CONTRAST_SUFFIX}"
    own.write_bytes(b"P5\n1 1\n255\n\xff")
    other.write_bytes(b"P5\n1 1\n255\n\xff")
    service = VideoRenderService(
        Settings(
            source_watermark_template_dir=template_dir,
            _env_file=None,
        )
    )

    assert service._watermark_template_paths(
        "@Creator", suffix=renderer_module._WATERMARK_CONTRAST_SUFFIX
    ) == (own,)


def test_persistent_mark_produces_whole_source_region_with_exact_footprint() -> None:
    template = replace(
        _template(),
        x=renderer_module._WATERMARK_SCAN_X + 100,
        y=renderer_module._WATERMARK_SCAN_Y + 100,
    )
    regions = VideoRenderService._persistent_regions_for_templates(
        _payload([_wordmark()] * 5),
        templates=[template],
        duration_seconds=42.0,
    )

    assert len(regions) == 1
    region = regions[0]
    assert (region.start, region.end) == (0.0, 42.0)
    assert region.footprint is not None
    assert sum(sum(row) for row in region.footprint) == template.population


def test_mark_absent_from_most_frames_is_not_persistent() -> None:
    template = replace(
        _template(),
        x=renderer_module._WATERMARK_SCAN_X + 100,
        y=renderer_module._WATERMARK_SCAN_Y + 100,
    )
    regions = VideoRenderService._persistent_regions_for_templates(
        _payload([_wordmark(), *[_blank() for _ in range(9)]]),
        templates=[template],
        duration_seconds=30.0,
    )

    assert regions == ()


@pytest.mark.asyncio
async def test_final_render_scan_includes_persistent_templates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = VideoRenderService(
        Settings(
            source_watermark_template_dir=tmp_path / "templates",
            _env_file=None,
        )
    )
    persistent = (_region_at(100, 1400, 200, 80),)
    observed: dict[str, object] = {}

    async def fake_persistent(
        source_path: Path,
        *,
        source_account: str,
        duration_seconds: float,
        scan_start: float,
        scan_end: float,
    ) -> tuple[renderer_module._WatermarkCleanupRegion, ...]:
        observed.update(
            source_path=source_path,
            source_account=source_account,
            duration_seconds=duration_seconds,
            scan_start=scan_start,
            scan_end=scan_end,
        )
        return persistent

    monkeypatch.setattr(
        service,
        "_detect_persistent_watermark_regions",
        fake_persistent,
    )
    output = tmp_path / "render.mp4"

    regions = await service._detect_watermark_cleanup_regions(
        output,
        source_account="creator",
        duration_seconds=30.0,
    )

    assert regions == persistent
    assert observed == {
        "source_path": output,
        "source_account": "creator",
        "duration_seconds": 30.0,
        "scan_start": 0.0,
        "scan_end": 30.0,
    }


@pytest.mark.asyncio
async def test_framing_out_a_mark_produces_a_source_it_can_no_longer_be_found_in(
    tmp_path,
) -> None:
    """The step itself, on a real file, not the decision in isolation.

    Every other case here calls the geometry and stops. This runs the crop the
    renderer runs, on a clip carrying a real detected mark, and then puts the
    detector back over the result - which is the only claim that matters and the
    one no unit test of the rectangle can make.
    """

    _require_ffmpeg()
    clip = tmp_path / "marked.mp4"
    _synth_marked_clip(clip, duration=16.0, mark_from=5.0, mark_to=9.0)
    root = tmp_path / "templates"
    _install(root, "synth_account", _capture_template_from(clip, timestamp=7.0))
    # This fixture's mark sits 21.9% up from the bottom edge, past the shipped
    # default of 20%; the real reference mark sits at 15.7% and clears it. The
    # share is raised so the case under test is the crop, not the budget.
    service = VideoRenderService(
        settings=Settings(
            mock_mode=True,
            render_output_dir=tmp_path,
            source_watermark_template_dir=root,
            source_mark_max_crop_share=0.25,
            _env_file=None,
        )
    )

    regions = await service._detect_source_watermark_regions(
        clip, source_account="synth_account", duration_seconds=16.0
    )
    assert regions, "the fixture must carry a detectable mark for this to mean anything"

    cropped = tmp_path / "cropped.mp4"
    crop = await service._frame_out_source_mark(
        clip,
        cropped,
        regions,
        source_width=renderer_module.VERTICAL_WIDTH,
        source_height=renderer_module.VERTICAL_HEIGHT,
    )

    assert crop is not None, "a mark in the scan band must be affordable to frame out"
    assert cropped.is_file() and cropped.stat().st_size > 0

    survivors = await service._detect_source_watermark_regions(
        cropped, source_account="synth_account", duration_seconds=16.0
    )
    await service.aclose()

    assert survivors == (), "the mark must be gone from the cropped source"


@pytest.mark.asyncio
async def test_framing_uses_source_pixels_not_the_detector_fit(tmp_path) -> None:
    """The two coordinate spaces are not the same and mixing them is silent.

    Detection reports in the normalised 1080x1920 fit; the crop is applied to
    the source's own pixels. A 1080x1540 source is padded 190px top and bottom
    to reach the fit, so a mark at fit y=1521 is at source y=1331. Handing fit
    coordinates to a source-pixel crop computes a 19px bottom margin instead of
    209px, returns a crop that keeps rows 0..1519, and leaves the mark on screen
    - and nothing downstream looks, because the detector is not run again.

    Measured on the example_creator_e source this is exactly what happened.
    """

    service = _service(tmp_path)
    # As the detector reports it, in fit coordinates.
    detected = renderer_module._WatermarkCleanupRegion(
        start=4.75, end=10.5, x_position=320, y_position=1521, width=440, height=134
    )

    crop = service._crop_clearing_source_marks(
        (detected,), source_width=1080, source_height=1540
    )

    assert crop is not None, "13.6% of a 1540px frame is affordable"
    _x, y, _width, height = crop
    # The mark occupies source rows 1331..1465.
    assert y + height <= 1331, (
        "the crop must clear the mark in SOURCE pixels, not fit pixels"
    )


# --- per-rendered-frame refinement -----------------------------------------
#
# These marks are wipe animations: a bar sweeps the band and swaps the broadcast
# text for the creator's, then sweeps back. Measured on a real one it reaches
# 940 px/s against a 10px bar, so the 4fps detection scan samples it up to 235px
# apart and cannot track it. The union of its positions is the whole band, so a
# scan-rate footprint degenerates to painting the band on every frame - which is
# the behaviour the footprint was meant to replace.
#
# Refining at the render's own frame rate is affordable because it only needs
# the box already located: measured 1.69s for 345 frames of a 460x140 box,
# against 1.05s for the 23 whole frames the 4fps scan of the same window costs.


def test_each_rendered_frame_gets_its_own_shape() -> None:
    """One span per frame, each carrying only what was lit in that frame."""

    width, height, frames = 6, 2, 4
    # A 1px bar stepping right one column per frame.
    payload = bytearray()
    for index in range(frames):
        for _row in range(height):
            payload.extend(
                bytes(255 if column == index else 0 for column in range(width))
            )

    spans = renderer_module.frame_masks_to_spans(
        bytes(payload),
        width=width,
        height=height,
        start=10.0,
        end=10.4,
        envelope=0,
    )

    assert len(spans) == frames
    for index, span in enumerate(spans):
        lit = [c for c in range(width) if span.rows[0][c]]
        assert lit == [index], f"span {index} should cover only column {index}"


def test_the_spans_tile_the_window_they_were_measured_over() -> None:
    payload = bytes([255] * (4 * 1 * 3))

    spans = renderer_module.frame_masks_to_spans(
        bytes(payload), width=4, height=1, start=2.0, end=2.3, envelope=0
    )

    assert spans[0].start == pytest.approx(2.0)
    assert spans[-1].end == pytest.approx(2.3)
    for previous, following in zip(spans, spans[1:]):
        assert following.start == pytest.approx(previous.end)


def test_a_frame_with_nothing_lit_yields_an_empty_shape_not_a_gap() -> None:
    """Between sweeps the band is clear, and repairing it then is pure damage."""

    width, height = 4, 1
    payload = bytes([255] * width + [0] * width)

    spans = renderer_module.frame_masks_to_spans(
        bytes(payload), width=width, height=height, start=0.0, end=0.2, envelope=0
    )

    assert len(spans) == 2
    assert any(spans[0].rows[0])
    assert not any(spans[1].rows[0]), "an empty frame must still hold its place"


def test_a_truncated_final_frame_is_discarded_rather_than_guessed() -> None:
    payload = bytes([255] * 4 + [255] * 2)

    spans = renderer_module.frame_masks_to_spans(
        bytes(payload), width=4, height=1, start=0.0, end=0.2, envelope=0
    )

    assert len(spans) == 1


def test_cover_spans_every_region_and_its_whole_window() -> None:
    from services.renderer import _WatermarkCleanupRegion, source_mark_cover

    regions = (
        _WatermarkCleanupRegion(
            start=1.0, end=4.0, y_position=1700,
            x_position=820, width=200, height=100,
        ),
        _WatermarkCleanupRegion(
            start=3.0, end=6.0, y_position=1720,
            x_position=860, width=200, height=100,
        ),
    )

    cover = source_mark_cover(
        regions, fit_width=1080, fit_height=1920, max_share=0.2
    )

    assert (cover.x, cover.y) == (820, 1700)
    assert cover.x + cover.width == 1060
    assert cover.y + cover.height == 1820
    assert (cover.start, cover.end) == (1.0, 6.0)


def test_a_cover_larger_than_the_bound_is_refused() -> None:
    """A plate over that much picture is a worse edit than the crop it avoids."""

    from services.renderer import _WatermarkCleanupRegion, source_mark_cover

    regions = (
        _WatermarkCleanupRegion(
            start=0.0, end=5.0, y_position=200,
            x_position=100, width=880, height=1400,
        ),
    )

    assert source_mark_cover(
        regions, fit_width=1080, fit_height=1920, max_share=0.12
    ) is None


def test_no_regions_means_no_cover() -> None:
    from services.renderer import source_mark_cover

    assert source_mark_cover(
        (), fit_width=1080, fit_height=1920, max_share=0.12
    ) is None


def test_covering_can_be_switched_off_entirely() -> None:
    from services.renderer import _WatermarkCleanupRegion, source_mark_cover

    regions = (
        _WatermarkCleanupRegion(
            start=0.0, end=5.0, y_position=1700,
            x_position=820, width=200, height=100,
        ),
    )

    assert source_mark_cover(
        regions, fit_width=1080, fit_height=1920, max_share=0.0
    ) is None


@pytest.mark.asyncio
async def test_refinement_keeps_what_the_frame_lit_outside_the_stored_shape(
    tmp_path, monkeypatch
) -> None:
    """The wipe bar sweeps outside the template, so intersecting loses it.

    Bounding each frame by the stored shape was right while the fill invented
    pixels: masking more meant damaging more. With a clean plate the fill is
    real footage, so covering the bar costs nothing and leaving it uncovered is
    the most visible artefact on screen - it survived every repair until now.

    The lit column sits far enough from the stored shape that the envelope
    around one cannot reach the other, or this would pass whatever the rule is.
    """

    from services.video_inpainting import InpaintingRegion

    width, height = 40, 2
    stored = tuple(bytes([1, 1] + [0] * (width - 2)) for _ in range(height))
    lit = [0] * width
    lit[30] = 1
    region = InpaintingRegion(
        start_time=1.0, end_time=1.1, x=0, y=0,
        width=width, height=height, footprint=stored,
    )

    async def fake_stream(_self, _path, _region):
        row = bytes(255 if v else 0 for v in lit)
        return row * height

    monkeypatch.setattr(
        renderer_module.VideoRenderService, "_stream_region_mask", fake_stream
    )
    service = _service(tmp_path)

    refined = (await service._refine_region_footprints(tmp_path / "x.mp4", (region,)))[0]
    await service.aclose()

    covered = refined.footprint_timeline[0].rows[0]
    assert covered[30], "the column the frame lit outside the stored shape must survive"
    assert covered[0], "and the stored shape's own columns must still be covered"
    assert refined.footprint[0][30], "the union has to grow to admit it"


# --- residue rows split into runs ------------------------------------------


def _row_bits(columns: list[int]) -> int:
    """One residue row as the detector packs it: the MSB is column 0."""

    width = renderer_module.VERTICAL_WIDTH
    value = 0
    for column in columns:
        value |= 1 << (width - 1 - column)
    return value


def _residue_row(columns: list[int], *, row: int) -> int:
    """Place one packed row at ``row`` inside a whole-frame residue."""

    shift = (renderer_module.VERTICAL_HEIGHT - 1 - row) * renderer_module.VERTICAL_WIDTH
    return _row_bits(columns) << shift


def test_a_row_splits_into_runs_and_merges_only_nearby_ones() -> None:
    """The gap decides what counts as one piece of lettering."""

    gap = renderer_module._WATERMARK_ROW_RUN_GAP
    runs = renderer_module._watermark_row_runs

    assert runs(_row_bits([5])) == [(5, 5, 1)]
    assert runs(_row_bits([0, 1, 2])) == [(0, 2, 3)], "column 0 is the MSB"

    edge = renderer_module.VERTICAL_WIDTH - 1
    assert runs(_row_bits([edge])) == [(edge, edge, 1)]

    # 12 is the last lit column; the next run starts exactly `gap` clear pixels later.
    near = list(range(10, 13)) + list(range(13 + gap, 16 + gap))
    assert runs(_row_bits(near)) == [(10, 15 + gap, 6)], "a gap of the tolerance merges"

    far = list(range(10, 13)) + list(range(14 + gap, 17 + gap))
    assert runs(_row_bits(far)) == [(10, 12, 3), (14 + gap, 16 + gap, 3)], "one past splits"


def test_a_speck_sharing_a_scanline_no_longer_swallows_the_mark() -> None:
    """The @example_creator_d failure, reduced.

    Residue specks at x 19-100 shared rows with the wordmark at x 442-663. While
    each row collapsed to a single interval, the two fused into one blob 645px
    wide whose origin windows cost ~10,600 placements against a 1024 budget, so
    every window containing the true origin was discarded and the mark was never
    offered to the scorer. The blob for the mark alone costs a few hundred.
    """

    speck = list(range(19, 22))
    mark = list(range(442, 664))
    residue = 0
    for row in range(1438, 1448):
        residue |= _residue_row(speck + mark, row=row)

    blobs = renderer_module._watermark_residue_blobs(residue)
    spans = sorted((x0, x1) for _pop, x0, _y0, x1, _y1 in blobs)

    assert len(blobs) == 2, f"speck and mark must not fuse, got {spans}"
    assert spans[0] == (19, 21)
    assert spans[1] == (442, 663)
    widest = max(x1 - x0 + 1 for _pop, x0, _y0, x1, _y1 in blobs)
    assert widest == 222, "the mark's blob is its own width, not the row's span"
