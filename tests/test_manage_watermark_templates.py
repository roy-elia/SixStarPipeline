"""Operator CLI for capturing per-account source-watermark templates.

The marks used here are synthesised by the test with ffmpeg. No real creator mark
is ever committed.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

import manage_watermark_templates as cli
import services.renderer as renderer_module
from services.renderer import (
    build_watermark_template,
    decode_watermark_template_pgm,
)

SCAN_X = renderer_module._WATERMARK_SCAN_X
SCAN_Y = renderer_module._WATERMARK_SCAN_Y
SUFFIX = renderer_module._WATERMARK_TEMPLATE_SUFFIX
PREVIEW_SUFFIX = renderer_module._WATERMARK_TEMPLATE_PREVIEW_SUFFIX

#: Strokes matching tests/test_renderer_watermark.py's synthetic wordmark.
STROKES = ((0, 0, 31), (9, 7, 24), (21, 0, 31), (30, 13, 18), (44, 0, 31))
MARK_WIDTH = 48
MARK_POPULATION = sum(4 * height for _dx, _dy, height in STROKES) + MARK_WIDTH * 3


def _require_ffmpeg() -> None:
    if shutil.which("ffmpeg") is None:
        pytest.skip("FFmpeg is not installed")


def _synth_clip(path: Path, *, court_text: bool) -> None:
    """A dark panning clip with a static synthetic mark near the top of the crop.

    ``court_text`` adds a second bright band lower in the scan crop, standing in
    for painted court lettering. Capture has to be told to exclude it, which is
    what ``--box`` is for.
    """

    left = SCAN_X + 90
    top = SCAN_Y + 60
    boxes = [
        f"drawbox=x={left + delta_x}:y={top + delta_y}:w=4:h={height}"
        ":color=white:t=fill"
        for delta_x, delta_y, height in STROKES
    ]
    boxes.append(
        f"drawbox=x={left}:y={top + 38}:w={MARK_WIDTH}:h=3:color=white:t=fill"
    )
    if court_text:
        boxes.insert(
            0,
            f"drawbox=x={SCAN_X + 30}:y={SCAN_Y + 200}:w=260:h=40"
            ":color=white:t=fill",
        )
    filters = ",".join(
        [
            "eq=brightness=-0.45:saturation=0.25",
            "crop=1080:1920:'min(300,18*t)':'min(260,16*t)'",
            *boxes,
        ]
    )
    completed = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=1400x2200:rate=30:duration=8",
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
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if completed.returncode != 0:  # pragma: no cover - surfaces a broken fixture
        raise AssertionError(completed.stderr.decode("utf-8", "replace"))


def test_capture_installs_a_loadable_template_and_a_preview(tmp_path, capsys) -> None:
    _require_ffmpeg()
    clip = tmp_path / "clip.mp4"
    _synth_clip(clip, court_text=False)
    root = tmp_path / "templates"

    exit_code = cli.main(
        [
            "--template-dir",
            str(root),
            "capture",
            "--account",
            "@Synth_Account",
            "--video",
            str(clip),
            "--timestamp",
            "4.0",
        ]
    )

    assert exit_code == 0
    template_path = root / f"synth_account{SUFFIX}"
    preview_path = root / f"synth_account{PREVIEW_SUFFIX}"
    assert template_path.is_file()
    # A PNG the operator can actually open, so the capture can be eyeballed.
    assert preview_path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")

    template = build_watermark_template(
        "synth_account",
        decode_watermark_template_pgm(template_path.read_bytes()),
    )
    assert template.population == MARK_POPULATION
    assert (template.x, template.y) == (SCAN_X + 90, SCAN_Y + 60)
    assert f"population   : {MARK_POPULATION} px" in capsys.readouterr().out


def test_capture_is_pixel_consistent_with_what_the_detector_will_match(
    tmp_path,
) -> None:
    """Capture and matching share the prefilter, so a template matches its clip."""

    _require_ffmpeg()
    clip = tmp_path / "clip.mp4"
    _synth_clip(clip, court_text=False)
    root = tmp_path / "templates"
    assert (
        cli.main(
            [
                "--template-dir",
                str(root),
                "capture",
                "--account",
                "synth_account",
                "--video",
                str(clip),
                "--timestamp",
                "4.0",
            ]
        )
        == 0
    )

    mask = decode_watermark_template_pgm(
        (root / f"synth_account{SUFFIX}").read_bytes()
    )
    template = build_watermark_template("synth_account", mask)
    # Score the captured mask against itself through the detector's own metric.
    # Capture and detection now read the same whole-frame geometry, so the mask
    # packs straight into scan rows with no crop-offset translation.
    width = renderer_module.VERTICAL_WIDTH
    rows = []
    for row in range(renderer_module.VERTICAL_HEIGHT):
        offset = row * width
        value = 0
        for column in range(width):
            if mask[offset + column]:
                value |= 1 << (width - 1 - column)
        rows.append(value)
    iou = renderer_module._watermark_iou_at(
        rows,
        template,
        template.x,
        template.y,
        minimum=0.0,
    )
    assert iou == 1.0


def test_box_excludes_background_that_survived_the_static_intersection(
    tmp_path,
) -> None:
    """Without --box the drifting court band lands in the template; with it, not."""

    _require_ffmpeg()
    clip = tmp_path / "clip.mp4"
    _synth_clip(clip, court_text=True)
    root = tmp_path / "templates"

    unrestricted = cli.main(
        [
            "--template-dir",
            str(root),
            "capture",
            "--account",
            "wide",
            "--video",
            str(clip),
            "--timestamp",
            "4.0",
        ]
    )
    assert unrestricted == 0
    wide = build_watermark_template(
        "wide",
        decode_watermark_template_pgm((root / f"wide{SUFFIX}").read_bytes()),
    )
    assert wide.population > MARK_POPULATION

    assert (
        cli.main(
            [
                "--template-dir",
                str(root),
                "capture",
                "--account",
                "narrow",
                "--video",
                str(clip),
                "--timestamp",
                "4.0",
                "--box",
                f"0:{SCAN_Y + 40}:1080:80",
            ]
        )
        == 0
    )
    narrow = build_watermark_template(
        "narrow",
        decode_watermark_template_pgm((root / f"narrow{SUFFIX}").read_bytes()),
    )
    assert narrow.population == MARK_POPULATION
    assert (narrow.x, narrow.y) == (SCAN_X + 90, SCAN_Y + 60)


def test_capture_refuses_a_handle_that_is_not_a_plain_account_name(
    tmp_path,
    capsys,
) -> None:
    root = tmp_path / "templates"

    exit_code = cli.main(
        [
            "--template-dir",
            str(root),
            "capture",
            "--account",
            "../../etc/passwd",
            "--video",
            str(tmp_path / "missing.mp4"),
            "--timestamp",
            "1.0",
        ]
    )

    assert exit_code == 2
    assert "plain account name" in capsys.readouterr().err
    assert not root.exists()


def test_dry_run_reports_the_capture_without_installing_it(tmp_path, capsys) -> None:
    _require_ffmpeg()
    clip = tmp_path / "clip.mp4"
    _synth_clip(clip, court_text=False)
    root = tmp_path / "templates"

    assert (
        cli.main(
            [
                "--template-dir",
                str(root),
                "capture",
                "--account",
                "synth_account",
                "--video",
                str(clip),
                "--timestamp",
                "4.0",
                "--dry-run",
            ]
        )
        == 0
    )

    assert not (root / f"synth_account{SUFFIX}").exists()
    output = capsys.readouterr().out
    assert "dry run: nothing written" in output
    # The row profile is what lets a headless operator choose --box.
    assert "rows " in output


def test_capture_will_not_silently_replace_an_installed_template(
    tmp_path,
    capsys,
) -> None:
    _require_ffmpeg()
    clip = tmp_path / "clip.mp4"
    _synth_clip(clip, court_text=False)
    root = tmp_path / "templates"
    arguments = [
        "--template-dir",
        str(root),
        "capture",
        "--account",
        "synth_account",
        "--video",
        str(clip),
        "--timestamp",
        "4.0",
    ]

    assert cli.main(arguments) == 0
    assert cli.main(arguments) == 1
    assert "--force" in capsys.readouterr().err
    assert cli.main([*arguments, "--force"]) == 0


def test_capture_refuses_a_frame_with_no_isolatable_mark(tmp_path, capsys) -> None:
    _require_ffmpeg()
    empty = tmp_path / "empty.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=1080x1920:rate=30:duration=4",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-an",
            str(empty),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=True,
    )
    root = tmp_path / "templates"

    exit_code = cli.main(
        [
            "--template-dir",
            str(root),
            "capture",
            "--account",
            "synth_account",
            "--video",
            str(empty),
            "--timestamp",
            "2.0",
        ]
    )

    assert exit_code == 1
    assert "unusable capture" in capsys.readouterr().err
    assert not (root / f"synth_account{SUFFIX}").exists()


def test_list_and_show_report_installed_templates(tmp_path, capsys) -> None:
    _require_ffmpeg()
    clip = tmp_path / "clip.mp4"
    _synth_clip(clip, court_text=False)
    root = tmp_path / "templates"
    assert (
        cli.main(
            [
                "--template-dir",
                str(root),
                "capture",
                "--account",
                "synth_account",
                "--video",
                str(clip),
                "--timestamp",
                "4.0",
            ]
        )
        == 0
    )
    capsys.readouterr()

    assert cli.main(["--template-dir", str(root), "list"]) == 0
    listed = capsys.readouterr().out
    assert "@synth_account" in listed
    assert f"{MARK_POPULATION} px" in listed

    assert cli.main(["--template-dir", str(root), "show", "--account", "synth_account"]) == 0
    shown = capsys.readouterr().out
    assert f"bounding box : x={SCAN_X + 90} y={SCAN_Y + 60}" in shown

    assert cli.main(["--template-dir", str(root), "show", "--account", "absent"]) == 1


def test_list_flags_an_unusable_installed_template(tmp_path, capsys) -> None:
    root = tmp_path / "templates"
    root.mkdir()
    solid = bytearray(renderer_module._WATERMARK_FRAME_PIXELS)
    for row in range(100, 160):
        offset = row * renderer_module._WATERMARK_SCAN_WIDTH
        solid[offset + 100 : offset + 200] = b"\x01" * 100
    (root / f"dense{SUFFIX}").write_bytes(
        renderer_module.encode_watermark_template_pgm(bytes(solid))
    )

    assert cli.main(["--template-dir", str(root), "list"]) == 0
    assert "UNUSABLE" in capsys.readouterr().out


def test_static_intersection_keeps_only_content_that_held_still() -> None:
    """The isolation step that separates a nailed-down mark from moving footage."""

    width = renderer_module._WATERMARK_SCAN_WIDTH

    def rectangle(x: int) -> bytes:
        mask = bytearray(renderer_module._WATERMARK_FRAME_PIXELS)
        for row in range(100, 140):
            offset = row * width + x
            mask[offset : offset + 40] = b"\xff" * 40
        return bytes(mask)

    held_still = cli._static_mask([rectangle(100)] * 3)
    drifted = cli._static_mask([rectangle(100), rectangle(150), rectangle(200)])

    assert held_still.count(1) == 40 * 40
    assert drifted.count(1) == 0


def test_box_argument_must_stay_inside_the_capture_frame() -> None:
    with pytest.raises(SystemExit):
        cli.parse_args(
            [
                "capture",
                "--account",
                "a",
                "--video",
                "x.mp4",
                "--timestamp",
                "1",
                "--box",
                "0:0:1200:2000",
            ]
        )


def test_persistent_capture_mode_is_explicit() -> None:
    namespace = cli.parse_args(
        [
            "capture",
            "--account",
            "synth_account",
            "--video",
            "clip.mp4",
            "--timestamp",
            "4",
            "--persistent",
            "--dry-run",
        ]
    )

    assert namespace.persistent is True


def test_local_contrast_capture_mode_is_explicit_and_separate() -> None:
    namespace = cli.parse_args(
        [
            "capture",
            "--account",
            "synth_account",
            "--video",
            "clip.mp4",
            "--timestamp",
            "4",
            "--local-contrast",
            "--dry-run",
        ]
    )

    assert namespace.local_contrast is True
    assert namespace.persistent is False

    with pytest.raises(SystemExit):
        cli.parse_args(
            [
                "capture",
                "--account",
                "synth_account",
                "--video",
                "clip.mp4",
                "--timestamp",
                "4",
                "--local-contrast",
                "--persistent",
            ]
        )

    with pytest.raises(SystemExit):
        cli.parse_args(
            [
                "capture",
                "--account",
                "synth_account",
                "--video",
                "clip.mp4",
                "--timestamp",
                "4",
                "--phase-timestamp",
                "5",
                "--persistent",
            ]
        )


def test_phase_capture_installs_one_named_variant_per_timestamp(monkeypatch) -> None:
    namespace = cli.parse_args(
        [
            "capture",
            "--account",
            "synth_account",
            "--video",
            "clip.mp4",
            "--timestamp",
            "1.0",
            "--phase-timestamp",
            "2.0",
            "--phase-timestamp",
            "3.0",
            "--variant",
            "animated",
            "--dry-run",
        ]
    )
    captured: list[tuple[float, str]] = []

    def fake_capture(child) -> int:
        captured.append((child.timestamp, child.variant))
        return 0

    monkeypatch.setattr(cli, "capture", fake_capture)

    assert namespace.handler(namespace) == 0
    assert captured == [
        (1.0, "animated-phase-00"),
        (2.0, "animated-phase-01"),
        (3.0, "animated-phase-02"),
    ]


def _drawn_mask(scale: float) -> bytes:
    """The synthetic wordmark drawn natively at ``scale``, centred on a fixed point."""

    mask = bytearray(cli.CAPTURE_PIXELS)
    centre_x, centre_y = 540, 1300

    def fill(x0: float, y0: float, width: float, height: float) -> None:
        for y in range(round(centre_y + y0 * scale), round(centre_y + (y0 + height) * scale)):
            for x in range(round(centre_x + x0 * scale), round(centre_x + (x0 + width) * scale)):
                mask[y * cli.CAPTURE_WIDTH + x] = 1

    for delta_x, delta_y, height in STROKES:
        fill(delta_x - MARK_WIDTH / 2, delta_y - 20, 4, height)
    fill(-MARK_WIDTH / 2, 18, MARK_WIDTH, 3)
    return bytes(mask)


def _iou(left: bytes, right: bytes) -> float:
    both = sum(1 for a, b in zip(left, right) if a and b)
    either = sum(1 for a, b in zip(left, right) if a or b)
    return both / either


def test_scaled_variant_follows_a_mark_drawn_at_another_size() -> None:
    capture = _drawn_mask(1.0)
    native = _drawn_mask(1.15)
    resampled = cli._scale_mask(capture, 1.15)

    unscaled_iou = _iou(capture, native)
    scaled_iou = _iou(resampled, native)

    assert scaled_iou > unscaled_iou
    assert scaled_iou >= renderer_module._WATERMARK_TEMPLATE_MIN_IOU
    assert unscaled_iou < renderer_module._WATERMARK_TEMPLATE_MIN_IOU
    build_watermark_template("synth", resampled)


def test_scale_down_keeps_the_strokes_and_the_centre() -> None:
    capture = _drawn_mask(1.0)
    small = cli._scale_mask(capture, 0.85)
    original = build_watermark_template("synth", capture)
    shrunk = build_watermark_template("synth", small)

    assert shrunk.population < original.population
    assert shrunk.width < original.width and shrunk.height < original.height
    assert abs((shrunk.x + shrunk.width / 2) - (original.x + original.width / 2)) <= 1
    assert abs((shrunk.y + shrunk.height / 2) - (original.y + original.height / 2)) <= 1


def test_scale_of_one_is_the_identity_and_empty_stays_empty() -> None:
    capture = _drawn_mask(1.0)
    assert cli._scale_mask(capture, 1.0) == capture
    empty = bytes(cli.CAPTURE_PIXELS)
    assert cli._scale_mask(empty, 1.2) == empty


@pytest.mark.parametrize("value", ["", "1.0", "0.3", "2.5", "abc", "0.9,0.9", "0.7,0.8,0.9,1.1,1.2,1.3,1.4"])
def test_scales_are_bounded(value: str) -> None:
    with pytest.raises(Exception):
        cli._parse_scales(value)


def test_scales_parse_a_short_list() -> None:
    assert cli._parse_scales("0.85, 1.15") == (0.85, 1.15)


def test_capture_with_scales_installs_the_capture_and_one_variant_per_size(tmp_path) -> None:
    _require_ffmpeg()
    clip = tmp_path / "clip.mp4"
    _synth_clip(clip, court_text=False)
    root = tmp_path / "templates"

    exit_code = cli.main(
        [
            "--template-dir", str(root),
            "capture",
            "--account", "synth_account",
            "--video", str(clip),
            "--timestamp", "4.0",
            "--scales", "0.85,1.15",
        ]
    )

    assert exit_code == 0
    names = sorted(path.name for path in root.glob(f"*{SUFFIX}"))
    assert names == [
        f"synth_account{SUFFIX}",
        f"synth_account@s085{SUFFIX}",
        f"synth_account@example_creator_o{SUFFIX}",
    ]
    populations = {
        name: build_watermark_template(
            "synth_account",
            decode_watermark_template_pgm((root / name).read_bytes()),
        ).population
        for name in names
    }
    assert populations[f"synth_account@s085{SUFFIX}"] < populations[f"synth_account{SUFFIX}"]
    assert populations[f"synth_account{SUFFIX}"] < populations[f"synth_account@example_creator_o{SUFFIX}"]
