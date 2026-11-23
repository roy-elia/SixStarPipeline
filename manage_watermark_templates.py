"""Capture and inspect per-account source-watermark templates.

The renderer's source-watermark detector does not ask "is this an overlay?" - two
generations of that question found the real mark and also fired on clean
broadcast footage. It asks "is this THAT creator's wordmark?", by matching a
stored binary mask of the mark against every scan frame. This script is how the
operator produces that stored mask.

Templates are the source creators' own graphics, so they live outside the
repository, in ``SOURCE_WATERMARK_TEMPLATE_DIR``, and are never committed.

Capture uses the exact ffmpeg prefilter and the exact normalised 1080x1920 scan
crop the detector uses, so a template captured from one clip matches another clip
of a different native resolution, and capture and matching are pixel-consistent
by construction.

Typical session::

    # 1. look at what the scan crop contains at a timestamp where the mark is up
    python manage_watermark_templates.py capture --account example_creator_c \\
        --video clip.mp4 --timestamp 11.5 --dry-run

    # 2. read the row profile, pick the rows the mark occupies, and install it
    python manage_watermark_templates.py capture --account example_creator_c \\
        --video clip.mp4 --timestamp 11.5 --box 0:60:330:70

    # 3. eyeball the preview PNG the command printed, then list what is installed
    python manage_watermark_templates.py list
"""

from __future__ import annotations

import argparse
import struct
import subprocess
import sys
import zlib
from pathlib import Path
from typing import Sequence

from config import get_settings
from services.renderer import (
    VERTICAL_HEIGHT,
    VERTICAL_WIDTH,
    _WATERMARK_FRAME_ROW_BYTES,
    _WATERMARK_MASK_FRAME_BYTES,
    _WATERMARK_CONTRAST_PREVIEW_SUFFIX,
    _WATERMARK_CONTRAST_SUFFIX,
    _WATERMARK_PERSIST_PREVIEW_SUFFIX,
    _WATERMARK_PERSIST_RADIUS_FRAMES,
    _WATERMARK_PERSIST_SUFFIX,
    _WATERMARK_SCAN_FPS,
    _WATERMARK_TEMPLATE_MAX_FILL_DENSITY,
    _WATERMARK_TEMPLATE_MIN_IOU,
    _WATERMARK_TEMPLATE_PREVIEW_SUFFIX,
    _WATERMARK_TEMPLATE_SUFFIX,
    _WATERMARK_TEMPLATE_VARIANT_PATTERN,
    _WatermarkTemplate,
    _watermark_mask_filter,
    build_watermark_template,
    decode_watermark_template_pgm,
    encode_watermark_template_pgm,
    normalize_watermark_template_handle,
)
from services.subprocess_security import (
    minimal_subprocess_environment,
    resolve_executable,
)

# Capture geometry. The detector searches the whole normalised fit, so capture
# has to cover it too: example_creator_l types its mark across the centre of frame and
# example_creator_m tucks its handle against the right edge, neither of which the old
# bottom-centre crop could ever see.
CAPTURE_WIDTH = VERTICAL_WIDTH
CAPTURE_HEIGHT = VERTICAL_HEIGHT
CAPTURE_PIXELS = CAPTURE_WIDTH * CAPTURE_HEIGHT
# Preview scale factor. A whole 1080x1920 mask is already large, so the PNG is
# written at 1:1.
PREVIEW_SCALE = 1
# Character grid used for the terminal map, so a headless operator can pick a
# --box without opening the PNG.
ASCII_COLUMNS = 66
ASCII_ROWS = 26
# Scale variants: a source size outside this band is a different mark, and every
# variant is matched against each scan, so the count stays small.
_MIN_SCALE = 0.6
_MAX_SCALE = 1.6
_MAX_SCALES = 6
_SCALE_MIN_COVERAGE = 0.4


def _grab_masks(
    video_path: Path,
    *,
    timestamp: float,
    frames: int,
    ffmpeg_bin: str,
    persist_radius: int | None = None,
    local_contrast: bool = False,
) -> list[bytes]:
    """Return ``frames`` consecutive scan masks centred on ``timestamp``.

    The masks come out of the same prefilter the detector runs, at the same scan
    frame rate, so consecutive samples are one scan period (1/_WATERMARK_SCAN_FPS
    seconds) apart.

    The frames are taken by index off the grid the detector itself scans, which
    is decimated from the start of the clip. Seeking with ``-ss`` restarts that
    grid at the seek point, so capture would sample moments between the
    detector's frames; for a mark that animates quickly that stores a shape the
    detector never sees, and the template then fails to match the very clip it
    was captured from. ``select`` cannot stand in for the seek either - with a
    raw output it re-emits the first matching frame for the whole span.

    So the whole prefiltered stream is read, bit-packed exactly as detection
    reads it, and only the wanted window is unpacked. Reading stops at that
    window, so a long source costs no more than a short one.
    """

    center = int(round(timestamp * _WATERMARK_SCAN_FPS))
    first = max(0, center - frames // 2)
    if persist_radius is not None:
        first = max(0, first - persist_radius)
    command = [
        resolve_executable(ffmpeg_bin),
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(video_path),
        "-vf",
        _watermark_mask_filter(
            fit_vertical=True,
            whole_frame=True,
            persist_radius=persist_radius,
            local_contrast=local_contrast,
        ),
        "-an",
        "-frames:v",
        str(first + frames),
        "-f",
        "rawvideo",
        "-pix_fmt",
        "monob",
        "pipe:1",
    ]
    process = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=minimal_subprocess_environment("media"),
    )
    assert process.stdout is not None
    wanted: list[bytes] = []
    index = 0
    while len(wanted) < frames:
        packed = process.stdout.read(_WATERMARK_MASK_FRAME_BYTES)
        if len(packed) < _WATERMARK_MASK_FRAME_BYTES:
            break
        if index >= first:
            wanted.append(packed)
        index += 1
    process.stdout.close()
    process.wait()
    stderr = process.stderr.read() if process.stderr else b""
    if process.stderr:
        process.stderr.close()
    if not wanted:
        if process.returncode not in (0, None) and stderr:
            raise SystemExit(
                f"ffmpeg failed while sampling {video_path}: "
                f"{stderr.decode('utf-8', 'replace').strip()}"
            )
        raise SystemExit(
            f"no frames decoded at t={timestamp:.3f}s; is the timestamp inside the clip?"
        )
    return [_unpack_scan_frame(packed) for packed in wanted]


def _unpack_scan_frame(packed: bytes) -> bytes:
    """Expand one bit-packed scan frame into one byte per pixel."""

    mask = bytearray(CAPTURE_PIXELS)
    for row in range(CAPTURE_HEIGHT):
        base = row * _WATERMARK_FRAME_ROW_BYTES
        out = row * CAPTURE_WIDTH
        for byte_index in range(_WATERMARK_FRAME_ROW_BYTES):
            value = packed[base + byte_index]
            if not value:
                continue
            column = byte_index * 8
            for bit in range(8):
                if value & (0x80 >> bit):
                    mask[out + column + bit] = 255
    return bytes(mask)


def _static_mask(masks: Sequence[bytes]) -> bytes:
    """Intersect sampled masks so only content that held still survives.

    A burned-in mark is nailed to the frame; the footage behind it pans, zooms
    and cuts. Intersecting a few consecutive scan frames therefore isolates the
    mark from bright background - painted court text, line markings, the crowd -
    without any assumption about what the background looks like.
    """

    static = bytearray(masks[0])
    for mask in masks[1:]:
        for index, value in enumerate(mask):
            if not value:
                static[index] = 0
    return bytes(1 if value > 127 else 0 for value in static)


def _apply_box(mask: bytes, box: tuple[int, int, int, int] | None) -> bytes:
    """Zero every pixel outside an operator-chosen rectangle of the frame."""

    if box is None:
        return mask
    left, top, width, height = box
    kept = bytearray(CAPTURE_PIXELS)
    for row in range(top, min(top + height, CAPTURE_HEIGHT)):
        offset = row * CAPTURE_WIDTH
        start = offset + left
        end = offset + min(left + width, CAPTURE_WIDTH)
        kept[start:end] = mask[start:end]
    return bytes(kept)


def _scale_mask(mask: bytes, scale: float) -> bytes:
    """Resample the mark about its own centre, keeping the frame geometry.

    A creator who redraws the same wordmark at a different size in each edit
    defeats a fixed-shape matcher, so each plausible size is installed as its
    own variant. A destination pixel is lit when at least ``_SCALE_MIN_COVERAGE``
    of the source area it maps back to is lit, which keeps thin strokes
    connected at scales below 1.
    """

    if scale == 1.0:
        return mask
    lit = [index for index, value in enumerate(mask) if value]
    if not lit:
        return mask
    rows = [index // CAPTURE_WIDTH for index in lit]
    cols = [index % CAPTURE_WIDTH for index in lit]
    top, bottom, left, right = min(rows), max(rows), min(cols), max(cols)
    centre_x = (left + right + 1) / 2
    centre_y = (top + bottom + 1) / 2
    half_w = (right - left + 1) * scale / 2
    half_h = (bottom - top + 1) * scale / 2
    scaled = bytearray(CAPTURE_PIXELS)
    for y in range(max(0, int(centre_y - half_h) - 1), min(CAPTURE_HEIGHT, int(centre_y + half_h) + 2)):
        src_top = int(centre_y + (y - centre_y) / scale)
        src_bottom = max(src_top + 1, int(centre_y + (y + 1 - centre_y) / scale))
        for x in range(max(0, int(centre_x - half_w) - 1), min(CAPTURE_WIDTH, int(centre_x + half_w) + 2)):
            src_left = int(centre_x + (x - centre_x) / scale)
            src_right = max(src_left + 1, int(centre_x + (x + 1 - centre_x) / scale))
            total = 0
            hits = 0
            for sy in range(max(0, src_top), min(CAPTURE_HEIGHT, src_bottom)):
                base = sy * CAPTURE_WIDTH
                window = mask[base + max(0, src_left) : base + min(CAPTURE_WIDTH, src_right)]
                total += len(window)
                hits += sum(window)
            if total and hits / total >= _SCALE_MIN_COVERAGE:
                scaled[y * CAPTURE_WIDTH + x] = 1
    return bytes(scaled)


def _parse_scales(value: str) -> tuple[float, ...]:
    """Parse ``--scales`` as a short comma list of sizes relative to the capture."""

    try:
        scales = tuple(float(part) for part in value.split(",") if part.strip())
    except ValueError as exc:  # pragma: no cover - argparse surfaces the message
        raise argparse.ArgumentTypeError("--scales must be comma-separated numbers") from exc
    if not scales or len(scales) > _MAX_SCALES:
        raise argparse.ArgumentTypeError(f"--scales takes 1 to {_MAX_SCALES} values")
    if any(not _MIN_SCALE <= item <= _MAX_SCALE or item == 1.0 for item in scales):
        raise argparse.ArgumentTypeError(
            f"--scales values must lie in {_MIN_SCALE}-{_MAX_SCALE} and differ from 1.0 "
            "(the capture itself is always installed)"
        )
    if len({round(item, 2) for item in scales}) != len(scales):
        raise argparse.ArgumentTypeError("--scales values must differ at two decimals")
    return scales


def _parse_box(value: str) -> tuple[int, int, int, int]:
    """Parse ``X:Y:W:H`` in normalised-fit coordinates."""

    parts = value.split(":")
    if len(parts) != 4:
        raise argparse.ArgumentTypeError("--box must look like X:Y:W:H")
    try:
        left, top, width, height = (int(part) for part in parts)
    except ValueError as exc:  # pragma: no cover - argparse surfaces the message
        raise argparse.ArgumentTypeError("--box values must be integers") from exc
    if width <= 0 or height <= 0:
        raise argparse.ArgumentTypeError("--box width and height must be positive")
    if (
        left < 0
        or top < 0
        or left + width > CAPTURE_WIDTH
        or top + height > CAPTURE_HEIGHT
    ):
        raise argparse.ArgumentTypeError(
            f"--box must stay inside the {CAPTURE_WIDTH}x"
            f"{CAPTURE_HEIGHT} capture frame"
        )
    return (left, top, width, height)


def _encode_png(mask: bytes, *, scale: int = PREVIEW_SCALE) -> bytes:
    """Render a capture mask as an 8-bit greyscale PNG for eyeballing."""

    width = CAPTURE_WIDTH * scale
    height = CAPTURE_HEIGHT * scale
    raw = bytearray()
    for row in range(CAPTURE_HEIGHT):
        offset = row * CAPTURE_WIDTH
        line = bytes(
            255 if value else 0
            for value in mask[offset : offset + CAPTURE_WIDTH]
        )
        scaled = b"".join(bytes([value]) * scale for value in line)
        for _repeat in range(scale):
            raw.append(0)  # filter type 0 (None)
            raw.extend(scaled)

    def chunk(kind: bytes, data: bytes) -> bytes:
        payload = kind + data
        return (
            struct.pack(">I", len(data))
            + payload
            + struct.pack(">I", zlib.crc32(payload) & 0xFFFF_FFFF)
        )

    return b"".join(
        (
            b"\x89PNG\r\n\x1a\n",
            chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)),
            chunk(b"IDAT", zlib.compress(bytes(raw), 9)),
            chunk(b"IEND", b""),
        )
    )


def _ascii_map(mask: bytes) -> str:
    """Render a coarse terminal view of the mask with scan-crop axis labels."""

    cell_width = CAPTURE_WIDTH / ASCII_COLUMNS
    cell_height = CAPTURE_HEIGHT / ASCII_ROWS
    lines = []
    for row in range(ASCII_ROWS):
        top = int(row * cell_height)
        bottom = max(top + 1, int((row + 1) * cell_height))
        cells = []
        for column in range(ASCII_COLUMNS):
            left = int(column * cell_width)
            right = max(left + 1, int((column + 1) * cell_width))
            count = 0
            for scan_row in range(top, bottom):
                offset = scan_row * CAPTURE_WIDTH
                count += sum(mask[offset + left : offset + right])
            area = (bottom - top) * (right - left)
            ratio = count / area if area else 0.0
            cells.append(" " if ratio < 0.05 else "." if ratio < 0.35 else "#")
        lines.append(f"  y{top:>3} |{''.join(cells)}|")
    return "\n".join(lines)


def _row_profile(mask: bytes) -> str:
    """Summarise lit pixels per scan row, collapsing empty stretches."""

    counts = [
        sum(mask[row * CAPTURE_WIDTH : (row + 1) * CAPTURE_WIDTH])
        for row in range(CAPTURE_HEIGHT)
    ]
    bands: list[str] = []
    row = 0
    while row < len(counts):
        if not counts[row]:
            row += 1
            continue
        start = row
        total = 0
        while row < len(counts) and counts[row]:
            total += counts[row]
            row += 1
        bands.append(f"rows {start}-{row - 1}: {total} px")
    return "; ".join(bands) or "no lit rows"


def _describe(template: _WatermarkTemplate) -> str:
    return (
        f"  population   : {template.population} px\n"
        f"  bounding box : x={template.x} y={template.y} "
        f"w={template.width} h={template.height} in the "
        f"{VERTICAL_WIDTH}x{VERTICAL_HEIGHT} fit\n"
        "  (position is informational: the matcher searches the whole frame)\n"
        f"  fill density : {template.fill_density:.3f} "
        f"(limit {_WATERMARK_TEMPLATE_MAX_FILL_DENSITY}, "
        f"match threshold IoU {_WATERMARK_TEMPLATE_MIN_IOU})"
    )


def _template_dir(namespace: argparse.Namespace) -> Path:
    if namespace.template_dir is not None:
        return namespace.template_dir.expanduser()
    return get_settings().source_watermark_template_dir.expanduser()


def _template_stem(handle: str, variant: str | None) -> str | None:
    """Build the file stem for an account's primary mark or one of its variants.

    One creator can stamp more than one mark - a two-line wordmark on one
    platform and a single-line variant on another - and those are different
    shapes, so each needs its own file. "@" separates handle from variant because
    a normalised handle can never contain one.
    """

    if variant is None:
        return handle
    label = variant.strip().casefold()
    if not _WATERMARK_TEMPLATE_VARIANT_PATTERN.fullmatch(label):
        return None
    return f"{handle}@{label}"


def capture(namespace: argparse.Namespace) -> int:
    """Sample a clip, isolate the static mark, and install it as a template."""

    handle = normalize_watermark_template_handle(namespace.account)
    if handle is None:
        print(
            f"refusing '{namespace.account}': a template handle must be a plain "
            "account name (lowercase letters, digits, dot, dash, underscore)",
            file=sys.stderr,
        )
        return 2
    video_path = namespace.video.expanduser()
    if not video_path.is_file():
        print(f"no such video: {video_path}", file=sys.stderr)
        return 2

    settings = get_settings()
    persist_radius = (
        _WATERMARK_PERSIST_RADIUS_FRAMES if namespace.persistent else None
    )
    masks = _grab_masks(
        video_path,
        timestamp=namespace.timestamp,
        frames=namespace.frames,
        ffmpeg_bin=settings.ffmpeg_bin,
        persist_radius=persist_radius,
        local_contrast=bool(getattr(namespace, "local_contrast", False)),
    )
    print(
        f"sampled {len(masks)} scan frame(s) around t={namespace.timestamp:.3f}s "
        f"at {_WATERMARK_SCAN_FPS} fps"
    )
    for index, mask in enumerate(masks):
        lit = sum(1 for value in mask if value > 127)
        print(f"  sample {index}: {lit} lit px")
    mask = _apply_box(_static_mask(masks), namespace.box)
    scale = getattr(namespace, "scale", 1.0)
    if scale != 1.0:
        mask = _scale_mask(mask, scale)
        print(f"resampled the capture to {scale:.2f}x about its centre")
    print(f"static mask after --box: {_row_profile(mask)}")
    print(_ascii_map(mask))

    try:
        template = build_watermark_template(handle, mask)
    except RuntimeError as exc:
        print(f"unusable capture: {exc}", file=sys.stderr)
        print(
            "Pick a timestamp where the mark is fully drawn, and use --box to keep "
            "only the rows the mark occupies (see the row profile above).",
            file=sys.stderr,
        )
        return 1
    print("captured template:")
    print(_describe(template))

    if namespace.dry_run:
        print("dry run: nothing written")
        return 0

    stem = _template_stem(handle, getattr(namespace, "variant", None))
    if stem is None:
        print(
            f"refusing variant '{namespace.variant}': use lowercase letters, "
            "digits, dot, dash or underscore",
            file=sys.stderr,
        )
        return 2
    root = _template_dir(namespace)
    root.mkdir(parents=True, exist_ok=True)
    root.chmod(0o700)
    if namespace.persistent:
        suffix = _WATERMARK_PERSIST_SUFFIX
        preview_suffix = _WATERMARK_PERSIST_PREVIEW_SUFFIX
    elif getattr(namespace, "local_contrast", False):
        suffix = _WATERMARK_CONTRAST_SUFFIX
        preview_suffix = _WATERMARK_CONTRAST_PREVIEW_SUFFIX
    else:
        suffix = _WATERMARK_TEMPLATE_SUFFIX
        preview_suffix = _WATERMARK_TEMPLATE_PREVIEW_SUFFIX
    template_path = root / f"{stem}{suffix}"
    preview_path = root / f"{stem}{preview_suffix}"
    if template_path.exists() and not namespace.force:
        print(
            f"{template_path} already exists; pass --force to replace it",
            file=sys.stderr,
        )
        return 1
    template_path.write_bytes(encode_watermark_template_pgm(mask))
    template_path.chmod(0o600)
    preview_path.write_bytes(_encode_png(mask))
    preview_path.chmod(0o600)
    print(f"template : {template_path}")
    print(f"preview  : {preview_path}")
    print(
        "Open the preview and confirm it shows only the creator's mark. Anything "
        "else in there - court paint, a scoreboard - would be matched as if it "
        "were part of the mark."
    )
    return 0


def capture_phase_set(namespace: argparse.Namespace) -> int:
    """Install distinct templates for the visible phases of an animated mark."""

    scales = getattr(namespace, "scales", None)
    if scales:
        # The capture itself, then one resampled variant per scale.
        base = namespace.variant
        first = argparse.Namespace(**{**vars(namespace), "scales": None})
        result = capture_phase_set(first)
        for scale in scales:
            if result:
                return result
            label = f"s{round(scale * 100):03d}"
            child = argparse.Namespace(
                **{
                    **vars(namespace),
                    "scales": None,
                    "scale": scale,
                    "variant": f"{base}-{label}" if base else label,
                }
            )
            result = capture_phase_set(child)
        return result
    timestamps = (namespace.timestamp, *namespace.phase_timestamp)
    if len(timestamps) == 1:
        return capture(namespace)
    base = (namespace.variant or "").strip().casefold()
    for index, timestamp in enumerate(timestamps):
        label = f"phase-{index:02d}" if not base else f"{base}-phase-{index:02d}"
        child = argparse.Namespace(
            **{
                **vars(namespace),
                "timestamp": timestamp,
                "variant": label,
                "phase_timestamp": [],
            }
        )
        result = capture(child)
        if result:
            return result
    action = "validated" if namespace.dry_run else "installed"
    print(
        f"{action} {len(timestamps)} phase template(s); the detector will match "
        "each independently and merge their time-varying footprints"
    )
    return 0


def show(namespace: argparse.Namespace) -> int:
    """Print what an installed template actually contains."""

    handle = normalize_watermark_template_handle(namespace.account)
    if handle is None:
        print(f"invalid account handle: {namespace.account}", file=sys.stderr)
        return 2
    stem = _template_stem(handle, getattr(namespace, "variant", None))
    if stem is None:
        print(f"invalid variant: {namespace.variant}", file=sys.stderr)
        return 2
    suffix = (
        _WATERMARK_PERSIST_SUFFIX
        if namespace.persistent
        else _WATERMARK_CONTRAST_SUFFIX
        if getattr(namespace, "local_contrast", False)
        else _WATERMARK_TEMPLATE_SUFFIX
    )
    path = _template_dir(namespace) / f"{stem}{suffix}"
    if not path.is_file():
        print(f"no template installed for @{handle} at {path}", file=sys.stderr)
        return 1
    mask = decode_watermark_template_pgm(path.read_bytes())
    template = build_watermark_template(handle, mask)
    print(f"@{handle} -> {path}")
    print(_describe(template))
    print(f"  row profile  : {_row_profile(mask)}")
    print(_ascii_map(mask))
    return 0


def list_templates(namespace: argparse.Namespace) -> int:
    """List installed templates and flag any that would fail to load."""

    root = _template_dir(namespace)
    if not root.is_dir():
        print(f"no template directory at {root}")
        return 0
    paths = sorted(
        (
            *root.glob(f"*{_WATERMARK_TEMPLATE_SUFFIX}"),
            *root.glob(f"*{_WATERMARK_CONTRAST_SUFFIX}"),
            *root.glob(f"*{_WATERMARK_PERSIST_SUFFIX}"),
        )
    )
    if not paths:
        print(f"no templates installed in {root}")
        return 0
    print(f"{len(paths)} template(s) in {root}")
    for path in paths:
        persistent = path.name.endswith(_WATERMARK_PERSIST_SUFFIX)
        local_contrast = path.name.endswith(_WATERMARK_CONTRAST_SUFFIX)
        suffix = (
            _WATERMARK_PERSIST_SUFFIX
            if persistent
            else _WATERMARK_CONTRAST_SUFFIX
            if local_contrast
            else _WATERMARK_TEMPLATE_SUFFIX
        )
        stem = path.name[: -len(suffix)]
        handle, _, variant = stem.partition("@")
        label = f"@{handle}" + (f" [{variant}]" if variant else "")
        if persistent:
            label += " [persistent]"
        elif local_contrast:
            label += " [local-contrast]"
        try:
            template = build_watermark_template(
                handle,
                decode_watermark_template_pgm(path.read_bytes()),
            )
        except RuntimeError as exc:
            print(f"  {label}: UNUSABLE - {exc}")
            continue
        print(
            f"  {label}: {template.population} px, "
            f"{template.width}x{template.height} at "
            f"({template.x},{template.y}), density {template.fill_density:.3f}"
        )
    return 0


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Capture and inspect per-account source-watermark templates used by the "
            "renderer's shape-specific mark detector."
        )
    )
    parser.add_argument(
        "--template-dir",
        type=Path,
        default=None,
        help="Override SOURCE_WATERMARK_TEMPLATE_DIR for this invocation.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    capture_parser = subparsers.add_parser(
        "capture",
        help="Capture one account's mark from a clip and install it.",
    )
    capture_parser.add_argument("--account", required=True)
    capture_parser.add_argument(
        "--variant",
        default=None,
        help=(
            "label for an additional mark this same account stamps, e.g. "
            "--variant tiktok. Omit for the account's primary mark. Every "
            "installed variant is matched against each scan."
        ),
    )
    capture_parser.add_argument("--video", type=Path, required=True)
    capture_parser.add_argument(
        "--timestamp",
        type=float,
        required=True,
        help="Seconds into the clip where the mark is fully drawn.",
    )
    capture_parser.add_argument(
        "--phase-timestamp",
        action="append",
        type=float,
        default=[],
        help=(
            "Additional seconds showing distinct animation phases. Supplying one "
            "or more installs phase-00, phase-01, ... variants instead of a single "
            "template, so a travelling cursor or wipe bar has its own shape."
        ),
    )
    capture_parser.add_argument(
        "--box",
        type=_parse_box,
        default=None,
        help=(
            "X:Y:W:H in scan-crop coordinates (0,0 is the top-left of the "
            f"{CAPTURE_WIDTH}x{CAPTURE_HEIGHT} crop). Keeps only this "
            "rectangle, so background that survived the static intersection is dropped."
        ),
    )
    capture_parser.add_argument(
        "--frames",
        type=int,
        default=3,
        help=(
            "Consecutive scan frames to intersect so only static content survives "
            "(default 3, one scan period apart). 1 disables the intersection."
        ),
    )
    capture_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report the capture and write nothing, to help choose --box.",
    )
    capture_parser.add_argument(
        "--force",
        action="store_true",
        help="Replace an existing template for this account.",
    )
    capture_parser.add_argument(
        "--persistent",
        action="store_true",
        help=(
            "Capture a mark composited into every frame using a temporal-minimum "
            "mask and install it for the persistent detector."
        ),
    )
    capture_parser.add_argument(
        "--local-contrast",
        action="store_true",
        help=(
            "Use the polarity-independent local-contrast detector for a dim grey "
            "or brightness-inverting mark. This installs .wmcontrast templates and "
            "does not lower the global bright-mask threshold."
        ),
    )
    capture_parser.add_argument(
        "--scales",
        type=_parse_scales,
        default=None,
        help=(
            "Comma-separated sizes (for example 0.85,1.15) relative to this capture. "
            "Installs the capture plus one resampled variant per size, for a creator "
            "who redraws the same wordmark at a different size in each edit. Every "
            "variant must be proven on held-out clips and the account's clean "
            "negative control before cleanup is enabled."
        ),
    )
    capture_parser.set_defaults(handler=capture_phase_set)

    show_parser = subparsers.add_parser(
        "show",
        help="Print an installed template's geometry and a terminal preview.",
    )
    show_parser.add_argument("--account", required=True)
    show_parser.add_argument("--variant", default=None)
    show_parser.add_argument("--persistent", action="store_true")
    show_parser.add_argument("--local-contrast", action="store_true")
    show_parser.set_defaults(handler=show)

    list_parser = subparsers.add_parser("list", help="List installed templates.")
    list_parser.set_defaults(handler=list_templates)

    namespace = parser.parse_args(argv)
    if getattr(namespace, "persistent", False) and getattr(
        namespace, "local_contrast", False
    ):
        parser.error("--persistent and --local-contrast are separate detector modes")
    if getattr(namespace, "persistent", False) and getattr(
        namespace, "phase_timestamp", ()
    ):
        parser.error("--persistent and --phase-timestamp are separate detector modes")
    if getattr(namespace, "frames", 1) < 1:
        parser.error("--frames must be at least 1")
    return namespace


def main(argv: Sequence[str] | None = None) -> int:
    namespace = parse_args(argv)
    return int(namespace.handler(namespace))


if __name__ == "__main__":
    raise SystemExit(main())
