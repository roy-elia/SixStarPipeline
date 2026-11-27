"""Self-hosted Remotion video rendering wrapper.

The live path acquires the source MP4 once, invokes the Remotion render bridge
as an isolated subprocess, validates the output with ffprobe, and returns a
content-hashed local RenderedAsset.
"""

from __future__ import annotations

import asyncio
import base64
import fcntl
import json
import math
import os
import re
import shutil
import time
from contextlib import asynccontextmanager
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import cached_property
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable
from uuid import uuid4

import httpx

from config import Settings, get_settings
from models import (
    CreativeBrief,
    MAX_TARGET_RENDER_SECONDS,
    MIN_TARGET_RENDER_SECONDS,
    SOURCE_END_TOLERANCE_SECONDS,
    VERTICAL_HEIGHT,
    VERTICAL_WIDTH,
    Platform,
    RenderProvider,
    RenderedAsset,
    SourceVideoAsset,
    VideoEditClip,
    VideoEditRole,
)
from services.downloader import SourceDownloadService
from services.gpu_inpainting import RemoteGpuInpaintingClient
from services.gpu_tunnel import GpuTunnelService
from services.failure_policy import render_failure_policy
from services.media_integrity import (
    probe_media_file,
    sha256_file,
    validate_rendered_media,
)
from services.reviewer_feedback import (
    REPAIRING_INPAINTING_BACKENDS,
    feedback_requires_clean_source_substitution,
    feedback_prefers_clean_footage,
    load_feedback_watermark_intervals,
)
from services.rights_ledger import RightsGrant, RightsLedger
from services.source_upscaler import SourceUpscaleService
from services.watermark_avoidance import clean_window_offset, clean_window_trim
from services.subprocess_security import communicate_with_cleanup, spawn_process
from services.video_inpainting import (
    FootprintSpan,
    InpaintingRegion,
    CleanPlateLocalAdapter,
    ProPainterAdapter,
    VsrLocalAdapter,
)
from services.watermark_scan_cache import WatermarkScanCache, WatermarkScanCacheKey
from services.watermark_policy import (
    watermark_cleanup_canary_ready,
    watermark_repair_policy_fingerprint,
    watermark_scan_policy_fingerprint,
)
from services.watermark_quarantine import WatermarkQuarantineStore
from services.watermark_quality import (
    effective_source_mark_cover_share,
    effective_source_mark_crop_share,
    source_mark_refinement_enabled,
    strict_watermark_quality,
    watermark_repair_backend_allowed,
)


class _RenderPhaseTimer:
    """Small monotonic phase ledger returned with terminal render outcomes."""

    def __init__(self, phase: str) -> None:
        self._phase = phase
        self._started_at = time.monotonic()
        self._durations: dict[str, float] = {}

    def begin(self, phase: str) -> None:
        now = time.monotonic()
        self._durations[self._phase] = self._durations.get(self._phase, 0.0) + (
            now - self._started_at
        )
        self._phase = phase
        self._started_at = now

    def snapshot(self) -> dict[str, float]:
        durations = dict(self._durations)
        durations[self._phase] = durations.get(self._phase, 0.0) + (
            time.monotonic() - self._started_at
        )
        return {name: round(max(0.0, value), 3) for name, value in durations.items()}


# The only source codec the renderer is trusted to decode frame-for-frame.
# Remotion draws frames through Chromium, whose HEVC support depends on the
# host's decoders and degrades by holding the last decoded frame rather than by
# failing: a 32s HEVC source rendered to a video that froze for 12 seconds in
# the middle while ffmpeg read the same file cleanly end to end. A silently
# frozen render is worse than a slow one, so anything that is not H.264 is
# re-encoded before it reaches the renderer.
_RENDERABLE_SOURCE_CODEC = "h264"

# --- Scan geometry --------------------------------------------------------
# Every scan crops the same rectangle out of the normalised 1080x1920 vertical
# fit, so a template captured from one source resolution matches a clip of any
# other resolution without rescaling the template itself.
#: The normalised vertical fit every detector coordinate is reported in,
#: and the composition's own canvas. That the two are the same is what lets
#: a cover rectangle cross from here into Remotion with no mapping at all.
_FIT_WIDTH = 1080
_FIT_HEIGHT = 1920
_WATERMARK_SCAN_X = 380
_WATERMARK_SCAN_Y = 1400
_WATERMARK_SCAN_WIDTH = 330
_WATERMARK_SCAN_HEIGHT = 260
_WATERMARK_SCAN_FPS = 4
#: Seconds of footage the mask pass decodes per second of wall clock. Measured
#: on the reference machine over a 32.4-second 1080x1920 source: 13.5 seconds
#: for the ffmpeg pass, which is independent of how many templates are matched
#: against the result. Template matching adds roughly 4.2 seconds each on top,
#: so a budget is a floor on throughput rather than a promise.
_WATERMARK_SCAN_REALTIME_FACTOR = 2.4
_WATERMARK_FRAME_PIXELS = _WATERMARK_SCAN_WIDTH * _WATERMARK_SCAN_HEIGHT
_WATERMARK_LEAD_SECONDS = 2.0
_WATERMARK_TAIL_SECONDS = 3.25
_WATERMARK_SOURCE_END_GUARD_SECONDS = 2.5
_WATERMARK_CLEANUP_WIDTH = 330
_WATERMARK_CLEANUP_HEIGHT = 160
# Headroom kept above the matched template so the cleanup box also covers the
# mark's soft edges and any drop shadow the mask threshold discarded.
_WATERMARK_CLEANUP_TOP_PADDING = 35
# Horizontal slack around the matched mark, mirroring the vertical padding.
_WATERMARK_CLEANUP_SIDE_PADDING = 48
# Slack around the template's own strokes when the glyph footprint is built.
# Two pixels absorb the seed wobble the tracker already allows; the rest covers
# the anti-aliased fringe that the luma threshold discards on either side of a
# stroke. Repairing only supra-threshold pixels would leave that fringe behind
# as a faint outline, and the post-render verifier uses the same threshold, so
# it could never catch it. Deliberately far below _WATERMARK_CLEANUP_TOP_PADDING,
# which is box slack rather than evidence of a 35px glow.
_WATERMARK_GLYPH_ENVELOPE_PIXELS = 6
# A footprint covering most of its own box is not a shape any more, and
# repairing it would be indistinguishable from the box it replaced. Above this
# share the region falls back to repairing the whole box.
_WATERMARK_GLYPH_MAX_BOX_SHARE = 0.60

# --- Mask prefilter -------------------------------------------------------
# ffmpeg reduces each scan frame to one byte per pixel before Python ever sees
# it, so the detector never decodes real video.  Two channels are kept:
#   * neutral   - bright, low-chroma pixels (white/grey wordmarks and text);
#   * saturated - mid-bright, strongly coloured pixels, so a magenta/red/green
#     bar survives instead of being erased by a neutral-only threshold.
# Capture and matching share this filter, which is what makes a stored template
# pixel-consistent with a live scan.
_WATERMARK_MASK_LUMA_MIN = 170
_WATERMARK_MASK_NEUTRAL_CHROMA_MAX = 40
_WATERMARK_MASK_SATURATED_LUMA_MIN = 60
# Chroma distance a pixel needs before the saturated channel keeps it.  This
# has to clear painted court surfaces by a real margin: a typical hard-court
# blue sits near |cr-128| = 52 as stored in a limited-range yuv420p source,
# while the reference magenta bar peaks above 100.
_WATERMARK_MASK_SATURATED_CHROMA_MIN = 75
_WATERMARK_MASK_TABLE = bytes(1 if value > 127 else 0 for value in range(256))

# --- Per-account template matching ----------------------------------------
# Detection asks "is this THAT creator's wordmark?", never "is this an
# overlay?".  Broadcast furniture - scoreboards, sponsor boards, painted court
# text - cannot answer yes by construction, because it does not have the shape
# of the stored mark, and camera motion is irrelevant because the comparison is
# positional and per-frame.
#
# Templates are operator-supplied and live outside the repository, under
# ``Settings.source_watermark_template_dir``, one file per source account.  No
# template means no detection: the scan is skipped entirely and nothing is ever
# edited.
_WATERMARK_PERSIST_SUFFIX = ".wmpersist.pgm"
_WATERMARK_PERSIST_PREVIEW_SUFFIX = ".wmpersist.preview.png"
_WATERMARK_PERSIST_RADIUS_FRAMES = 24
_WATERMARK_PERSIST_LUMA_MIN = 50
_WATERMARK_PERSIST_MIN_SHARE = 0.60
_WATERMARK_TEMPLATE_SUFFIX = ".wmtemplate.pgm"
_WATERMARK_TEMPLATE_PREVIEW_SUFFIX = ".wmtemplate.preview.png"
# Opt-in detector for dim grey or polarity-inverting marks. It is a separate
# suffix so one difficult account cannot weaken the global bright/saturated
# prefilter for every source.
_WATERMARK_CONTRAST_SUFFIX = ".wmcontrast.pgm"
_WATERMARK_CONTRAST_PREVIEW_SUFFIX = ".wmcontrast.preview.png"
_WATERMARK_CONTRAST_RADIUS = 9
_WATERMARK_CONTRAST_MIN = 18
_WATERMARK_TEMPLATE_HANDLE_PATTERN = re.compile(r"[a-z0-9][a-z0-9._-]{0,62}")
# Variant label for a second mark belonging to the same account, as in
# ``<handle>@<variant>.wmtemplate.pgm``.
_WATERMARK_TEMPLATE_VARIANT_PATTERN = re.compile(r"[a-z0-9][a-z0-9._-]{0,31}")
# Matching metric is intersection over union between the stored mark mask and
# the live frame mask inside the mark's own bounding box.  Bare overlap would
# let a large bright scoreboard "contain" a small wordmark and score 1.0; IoU
# charges for every lit pixel the mark does not explain, so a region several
# times the mark's size can never clear the bar.
#
# Measured on the reference clip: the fully-formed mark scores 0.82-0.94, the
# half-drawn animation frames on either side of it score 0.32-0.38, a frame
# flashed to full white scores 0.28, and every watermark-free frame scores
# below 0.06.  0.60 sits above all of those and below the mark's core.
_WATERMARK_TEMPLATE_MIN_IOU = 0.60
# A solid template would defeat IoU: for a window that is lit everywhere, IoU
# equals the template's own fill density, so a template denser than the
# threshold would match any saturated rectangle.  Templates are rejected above
# this density, which is strictly below _WATERMARK_TEMPLATE_MIN_IOU, so a
# flooded window can never satisfy the metric.
_WATERMARK_TEMPLATE_MAX_FILL_DENSITY = 0.45
# Population bounds. Too few pixels is not a distinctive shape; too many means
# the capture swallowed background instead of isolating the mark.
#
# The upper bound is a compute ceiling, not a safety property - the density
# guard above is what stops a template matching arbitrary bright regions, and
# it holds at any size. The old value was sized for the 330x260 bottom crop
# capture used to read; against the whole 1080x1920 fit it rejected legitimate
# centre-frame wordmarks, which are simply larger. 5% of the frame stays far
# below anything that could swallow a scene while admitting those marks.
_WATERMARK_TEMPLATE_MIN_PIXELS = 300
_WATERMARK_TEMPLATE_MAX_PIXELS = (VERTICAL_WIDTH * VERTICAL_HEIGHT) // 20
# Positional search window, in normalised 1080x1920 pixels, applied in both x
# and y.  It absorbs encoder wobble and a creator nudging the mark slightly
# between uploads without letting the match wander onto unrelated geometry.
_WATERMARK_TEMPLATE_SEARCH_RADIUS = 5
# Temporal rule. The mark animates - it fades and pulses in and out - so its
# first and last frames match weakly. Only the strong core has to clear the
# IoU bar, and it has to do so for this long before the existing LEAD/TAIL
# padding is applied around it.
#
# Expressed as a duration rather than a frame count because it is a statement
# about the mark, not about the scan rate. Half a second is what a fast mark
# actually holds still for: example_creator_l types its handle out and starts erasing
# it inside 0.6s, so it is fully drawn for two scan frames and the previous
# three-frame rule could never see it. Two frames of exact shape agreement at
# a residue-seeded placement, on top of the density guard, is still a far
# stronger claim than any single lucky frame.
_WATERMARK_TEMPLATE_MIN_RUN_SECONDS = 0.5
_WATERMARK_TEMPLATE_MIN_RUN_FRAMES = max(
    2, round(_WATERMARK_TEMPLATE_MIN_RUN_SECONDS * _WATERMARK_SCAN_FPS)
)
# A single frame is enough when it is this good. The run rule exists to stop one
# lucky frame triggering a repair, but "lucky" is a statement about how strong
# the match was, not about how many frames it lasted: two frames at the 0.60 bar
# and one frame at near-perfect agreement are not the same claim, and the second
# is the stronger one.
#
# It has to be an alternative rather than a relaxation because some marks are
# physically incapable of clearing the run rule. example_creator_l and example_creator_m type
# their handles out and start erasing inside half a second, so each is fully
# drawn for exactly one scan frame; the neighbouring frames fall to ~0.45 not
# because the mark is absent but because bright court behind a thin outline
# inflates the IoU union. Measured peaks on their own clips are 1.000 and 0.998,
# while the highest score reached over the clip/template pairs that were
# actually scored is 0.346. The bar therefore sits inside a 0.65-wide gap
# between real footage and a real mark, not against either edge of it.
#
# The margin is narrower in coverage than it once claimed. One of the eight
# clips in that negative set, N3_1, is byte-identical to a example_creator_m post and
# so carries that creator's mark. It stays a valid negative for the two
# templates it was scored against, which do not appear in it, but it was never
# scored against example_creator_m and cannot be counted as clean footage in general.
# The 0.65 gap therefore rests on seven genuinely clean clips. Rebuild the
# negative set before re-deriving this bar from it.
_WATERMARK_TEMPLATE_SOLO_IOU = 0.85
# Upper bound on an accepted run. A mark that matches for longer than this is
# treated as permanently composited and left alone: excising it would consume
# the whole clip, and the shape match - not the duration - is what makes the
# detection safe in the first place.
_WATERMARK_TEMPLATE_MAX_RUN_SECONDS = 8.0
# Boundary growth. The core run only contains frames where the mark is fully
# drawn; its fade-in and fade-out frames match too weakly to clear
# _WATERMARK_TEMPLATE_MIN_IOU, so the repaired window has to reach past the
# core or the mark's ghost survives at both ends.
#
# Growth walks outward from a confirmed core one scan frame at a time and stops
# at the first frame below this score, which tracks the mark's actual fade
# instead of assuming a fixed duration.  A fixed pad cannot do that job: the
# measured mark on the reference clip is visible for 2.25s while the previous
# 2.0s/3.25s pad repaired 6.0s, so 3.75s of clean footage was rewritten for
# nothing - visibly, because inpainting a region with no mark in it still
# alters the footage.
#
# This threshold sits below the highest score clean footage reaches (0.36
# measured), which is safe *only* because growth can never create a region.  It
# widens a window that a 3-frame core at 0.60 already justified; a clip with no
# core is never grown, so the weaker bar is never load-bearing on its own.
_WATERMARK_TEMPLATE_FADE_IOU = 0.25
# Hard cap on growth per side, so a faint long-lived partial match cannot drag
# the repaired window across the clip.
_WATERMARK_TEMPLATE_MAX_FADE_SECONDS = 2.0
# Slack added outside the grown window for the mark's soft edges and for the
# sub-frame boundary the 4fps scan cannot resolve.  Two scan periods.
_WATERMARK_TEMPLATE_BOUNDARY_PAD_SECONDS = 2 / _WATERMARK_SCAN_FPS
# Presence growth. Template agreement is the wrong question at the ends of an
# ANIMATED mark: its glyphs change, so IoU does not decay gently toward the fade
# bar, it collapses. Measured on the cached example_creator_c source, the frames after
# the core run score exactly 0.000 while the mark's cursor bar is still lit on
# screen, so no positive fade threshold can ever reach them. Growth therefore
# also accepts a frame whose repair box still carries this many lit mask pixels.
#
# Like the fade bar, this can only widen a window a full-strength core already
# justified; it can never create one, which is what keeps the weaker bar safe.
_WATERMARK_TAIL_MIN_PIXELS = 16
_WATERMARK_SCAN_CACHE_VERSION = "source-watermark-v3-persistent-template"


def _watermark_detector_parameters() -> dict[str, int | float | str | bool]:
    """Return every scalar detector constant for automatic cache invalidation."""

    return {
        name: value
        for name, value in globals().items()
        if name.startswith("_WATERMARK_")
        and isinstance(value, (bool, float, int, str))
    }


@dataclass(frozen=True, slots=True)
class _WatermarkCleanupRegion:
    """A bounded rendered-time cleanup window and its detected top edge."""

    start: float
    end: float
    y_position: int
    # The mark can now be anywhere in the frame, so a region has to carry its
    # own horizontal extent instead of downstream code assuming the old fixed
    # crop. Defaults reproduce that crop for any caller that still omits them.
    x_position: int = _WATERMARK_SCAN_X
    width: int = _WATERMARK_CLEANUP_WIDTH
    height: int = _WATERMARK_CLEANUP_HEIGHT
    # The mark's own pixels inside the box, in fit space: ``height`` rows of
    # ``width`` bytes, each 0 or 1, with the origin at (x_position, y_position).
    # A box repairs everything it covers, which is only correct when the mark is
    # the only thing in it. None keeps the whole-box behaviour.
    footprint: tuple[bytes, ...] | None = None
    # The same shape resolved over time, tiling ``start``..``end`` in order.
    # An animated mark is a different shape at each moment of its window, and
    # ``footprint`` is only their union - repairing that on every frame paints
    # over the mark's whole former extent long after it has left.
    footprint_timeline: tuple[FootprintSpan, ...] | None = None


@dataclass(frozen=True)
class _WatermarkTemplate:
    """One creator's mark, stored as a binary mask in the normalised scan crop.

    ``rows`` holds exactly ``height`` rows of ``width`` bytes, each byte 0 or 1,
    covering the mark's tight bounding box at ``(x, y)`` inside the scan crop.
    """

    account: str
    x: int
    y: int
    width: int
    height: int
    population: int
    rows: tuple[bytes, ...]

    @property
    def fill_density(self) -> float:
        """Return the fraction of the bounding box the mark actually occupies."""

        return self.population / (self.width * self.height)

    @cached_property
    def row_bits(self) -> tuple[int, ...]:
        """Each row as one integer, MSB = leftmost pixel, width bits wide."""

        packed: list[int] = []
        for row in self.rows:
            value = 0
            for pixel in row:
                value = (value << 1) | (1 if pixel else 0)
            packed.append(value)
        return tuple(packed)

    @cached_property
    def row_population(self) -> tuple[int, ...]:
        """Lit pixels per row, for the suffix bound in the IoU early exit."""

        return tuple(bits.bit_count() for bits in self.row_bits)


def _watermark_mask_filter(
    *,
    fit_vertical: bool,
    whole_frame: bool = False,
    packed: bool = True,
    persist_radius: int | None = None,
    local_contrast: bool = False,
) -> str:
    """Build the ffmpeg prefilter that reduces a frame to a 1-bit mask.

    ``fit_vertical`` mirrors the render-time 1080x1920 contain fit so that
    source-time scans, rendered-time scans and template capture all agree on
    where a mark lands. ``packed`` emits one bit per pixel, which detection
    wants for the volume it reads; capture leaves it off so it can index the
    mask a byte at a time.
    """

    neutral = (
        f"gt(lum(X,Y),{_WATERMARK_MASK_LUMA_MIN})"
        f"*lt(abs(cb(X,Y)-128),{_WATERMARK_MASK_NEUTRAL_CHROMA_MAX})"
        f"*lt(abs(cr(X,Y)-128),{_WATERMARK_MASK_NEUTRAL_CHROMA_MAX})"
    )
    saturated = (
        f"gt(lum(X,Y),{_WATERMARK_MASK_SATURATED_LUMA_MIN})"
        "*gt(max(abs(cb(X,Y)-128),abs(cr(X,Y)-128)),"
        f"{_WATERMARK_MASK_SATURATED_CHROMA_MIN})"
    )
    # Decimate before scaling: a full-length source would otherwise be rescaled
    # at its native frame rate only to have most frames discarded, which alone
    # can exhaust the analysis timeout.
    fit = (
        (
            f"scale={VERTICAL_WIDTH}:{VERTICAL_HEIGHT}:"
            "force_original_aspect_ratio=decrease,"
            f"pad={VERTICAL_WIDTH}:{VERTICAL_HEIGHT}:(ow-iw)/2:(oh-ih)/2:black,"
        )
        if fit_vertical
        else ""
    )
    # Both detection and capture read the whole frame, because creators put
    # their mark wherever they like. The legacy bottom crop remains only for
    # rendered-output scans keyed to installed pre-whole-frame templates. The
    # thresholds and the geq expression are identical either way, so capture and
    # matching stay pixel-consistent.
    #
    # monob packs the detection output to one bit per pixel - verified
    # byte-identical to thresholding the gray output, at an eighth of the
    # payload, which is what makes a whole-frame scan affordable.
    if persist_radius is not None:
        return (
            f"fps={_WATERMARK_SCAN_FPS},"
            f"{fit}"
            "format=gray,"
            f"tmedian=radius={persist_radius}:percentile=0,"
            f"geq=lum='if(gt(lum(X,Y),{_WATERMARK_PERSIST_LUMA_MIN}),255,0)',"
            "format=gray" + (",format=monob" if packed else "")
        )
    if local_contrast:
        # Absolute difference against a local low-pass image is polarity
        # independent: a dim grey mark on dark footage and the same mark
        # inverted over a white shirt produce the same binary geometry. This
        # path runs only when an account has an explicit .wmcontrast template.
        return (
            f"fps={_WATERMARK_SCAN_FPS},"
            f"{fit}"
            "format=gray,split[detail][soft];"
            f"[soft]boxblur={_WATERMARK_CONTRAST_RADIUS}:1[background];"
            "[detail][background]blend="
            f"all_expr='if(gt(abs(A-B),{_WATERMARK_CONTRAST_MIN}),255,0)',"
            "format=gray" + (",format=monob" if packed else "")
        )
    if whole_frame:
        return (
            f"fps={_WATERMARK_SCAN_FPS},"
            f"{fit}"
            "format=yuv444p,"
            f"geq=lum='if({neutral}+{saturated},255,0)':cb=128:cr=128,"
            "format=gray" + (",format=monob" if packed else "")
        )
    return (
        f"fps={_WATERMARK_SCAN_FPS},"
        f"{fit}"
        f"crop={_WATERMARK_SCAN_WIDTH}:{_WATERMARK_SCAN_HEIGHT}:"
        f"{_WATERMARK_SCAN_X}:{_WATERMARK_SCAN_Y},"
        "format=yuv444p,"
        f"geq=lum='if({neutral}+{saturated},255,0)':cb=128:cr=128,format=gray"
    )


def _discard_watermark_qa_previews(
    preview_paths: Sequence[str],
    *,
    beside: Path,
) -> None:
    """Best-effort removal without letting an adapter widen the delete scope."""

    allowed_parent = beside.expanduser().resolve(strict=False).parent
    for raw_path in preview_paths:
        candidate = Path(raw_path).expanduser()
        try:
            if candidate.is_symlink():
                continue
            resolved = candidate.resolve(strict=True)
            if (
                resolved.parent != allowed_parent
                or resolved.suffix.casefold() != ".png"
                or ".watermark-qa-" not in resolved.name
            ):
                continue
            resolved.unlink()
        except OSError:
            continue


def normalize_watermark_template_handle(account: str) -> str | None:
    """Return the filesystem-safe template handle for a source account.

    Normalisation matches ``Settings.source_watermark_cleanup_accounts`` so the
    allowlist and the template directory are keyed identically.  Anything that
    is not a plain handle - a path separator, a traversal segment, an empty
    string - returns ``None`` rather than a sanitised guess.
    """

    handle = account.strip().casefold().lstrip("@")
    if not _WATERMARK_TEMPLATE_HANDLE_PATTERN.fullmatch(handle):
        return None
    return handle


#: Geometries a stored template may use. Capture writes the whole normalised
#: fit, because creators put their mark wherever they like - centre frame, off
#: to one side - and a template can only be built from a mask that contains it.
#: The old bottom-centre crop is still read so templates captured before the
#: whole-frame scan keep working without recapture.
_WATERMARK_TEMPLATE_GEOMETRIES = {
    (VERTICAL_WIDTH, VERTICAL_HEIGHT),
    (_WATERMARK_SCAN_WIDTH, _WATERMARK_SCAN_HEIGHT),
}


def _watermark_template_geometry(pixel_count: int) -> tuple[int, int]:
    """Resolve a supported geometry from a mask's length, or fail loudly."""

    for width, height in _WATERMARK_TEMPLATE_GEOMETRIES:
        if pixel_count == width * height:
            return width, height
    raise ValueError("watermark template mask has the wrong pixel count")


def encode_watermark_template_pgm(mask: bytes) -> bytes:
    """Serialise a captured mask as a binary PGM (P5) template file.

    The geometry follows the mask, so a whole-frame capture and a legacy
    bottom-crop capture both round-trip through the same function.
    """

    width, height = _watermark_template_geometry(len(mask))
    header = f"P5\n{width} {height}\n255\n".encode("ascii")
    return header + bytes(255 if value else 0 for value in mask)


def decode_watermark_template_pgm(payload: bytes) -> bytes:
    """Return the mask bytes (0 or 1) held in a binary PGM template."""

    if not payload.startswith(b"P5"):
        raise RuntimeError("watermark template is not a binary PGM file")
    fields: list[int] = []
    cursor = 2
    while len(fields) < 3:
        while cursor < len(payload) and payload[cursor : cursor + 1].isspace():
            cursor += 1
        if cursor < len(payload) and payload[cursor : cursor + 1] == b"#":
            while cursor < len(payload) and payload[cursor : cursor + 1] != b"\n":
                cursor += 1
            continue
        start = cursor
        while cursor < len(payload) and not payload[cursor : cursor + 1].isspace():
            cursor += 1
        token = payload[start:cursor]
        if not token.isdigit():
            raise RuntimeError("watermark template has a malformed PGM header")
        fields.append(int(token))
    width, height, maximum = fields
    if (width, height) not in _WATERMARK_TEMPLATE_GEOMETRIES or maximum != 255:
        raise RuntimeError(
            "watermark template was not captured in a normalised scan geometry"
        )
    pixels = payload[cursor + 1 :]
    if len(pixels) != width * height:
        raise RuntimeError("watermark template has a truncated pixel payload")
    return pixels.translate(_WATERMARK_MASK_TABLE)


def build_watermark_template(account: str, mask: bytes) -> _WatermarkTemplate:
    """Validate a captured mask and reduce it to a matchable template.

    Only the mark's own tight bounding box is kept. The matcher searches the
    whole frame for that shape, so where the mask happened to sit at capture
    time carries no meaning, and a whole-frame capture and a legacy bottom-crop
    capture of the same mark produce the same template.

    The population and density bounds are what stop a useless or dangerous
    template from ever reaching the matcher: a nearly empty mask has no shape
    to match, and a mask denser than ``_WATERMARK_TEMPLATE_MAX_FILL_DENSITY``
    would let a flooded window clear the IoU threshold on brightness alone.
    """

    try:
        width, height = _watermark_template_geometry(len(mask))
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc
    rows = [
        mask[offset : offset + width]
        for offset in range(0, width * height, width)
    ]
    lit_rows = [index for index, row in enumerate(rows) if any(row)]
    if not lit_rows:
        raise RuntimeError("watermark template mask is empty")
    top = lit_rows[0]
    bottom = lit_rows[-1]
    left = min(row.index(1) for row in rows[top : bottom + 1] if any(row))
    right = max(
        len(row) - 1 - row[::-1].index(1)
        for row in rows[top : bottom + 1]
        if any(row)
    )
    width = right - left + 1
    height = bottom - top + 1
    cropped = tuple(row[left : right + 1] for row in rows[top : bottom + 1])
    population = sum(sum(row) for row in cropped)
    if not (
        _WATERMARK_TEMPLATE_MIN_PIXELS
        <= population
        <= _WATERMARK_TEMPLATE_MAX_PIXELS
    ):
        raise RuntimeError(
            "watermark template population is outside the supported range"
        )
    template = _WatermarkTemplate(
        account=account,
        x=left,
        y=top,
        width=width,
        height=height,
        population=population,
        rows=cropped,
    )
    if template.fill_density > _WATERMARK_TEMPLATE_MAX_FILL_DENSITY:
        raise RuntimeError(
            "watermark template is too solid to distinguish from a lit rectangle"
        )
    return template


#: Whole-frame scan geometry. The mask now covers the entire normalised fit, so
#: a mark is found wherever the creator put it rather than only where the old
#: fixed crop happened to look.
_WATERMARK_FRAME_ROW_BYTES = VERTICAL_WIDTH // 8
_WATERMARK_MASK_FRAME_BYTES = _WATERMARK_FRAME_ROW_BYTES * VERTICAL_HEIGHT
#: Frames ANDed together to keep only screen-static content. 3 frames = 0.75s.
#: Longer windows are a false-negative trap, and how much longer is not a free
#: choice: the residue has to keep at least _WATERMARK_ANCHOR_MIN_BLOB_SHARE of
#: the mark for it to seed a placement at all. A mark that types itself out and
#: starts erasing inside 0.6s only overlaps itself across two frames, so at 3
#: frames its residue fell under that share and it was never seeded - detection
#: failed on the clip the template had been captured from. Pairs with
#: _WATERMARK_TEMPLATE_MIN_RUN_SECONDS, which makes the same 0.5s statement
#: about the match itself.
_WATERMARK_STATIC_FRAMES = 3
#: Lag used to cancel content that is lit at a distant moment too. Painted court
#: lettering, scoreboards, locked-off shots and freeze frames are all lit at
#: both lags; a transient overlay is not.
_WATERMARK_TRANSIENT_LAG_FRAMES = 8
#: Placement budgets. A pinned wordmark is a compact blob costing a few hundred
#: placements; a wide thin blob (a bright horizon line, a subtitle rule) implies
#: tens of thousands. Cheapest-first ordering is load-bearing - any other order
#: lets one wide blob eat the budget and lose the real mark.
_WATERMARK_ANCHOR_BLOB_BUDGET = 1024
_WATERMARK_ANCHOR_FRAME_BUDGET = 2048
#: Horizontal gap, in pixels, that still counts as one piece of lettering when a
#: residue row is split into runs.
#:
#: A row used to contribute a single interval spanning its leftmost and rightmost
#: lit pixel, so any speck sharing a scanline with the mark stretched the blob
#: across everything between them. Measured on @example_creator_d / FakeYtId003: residue
#: specks at x 19-100 share rows with a wordmark at x 442-663, which grew one
#: blob 19..663 wide, cost ~10,600 placements against the 1024 budget above, and
#: discarded the only windows containing the true origin. Splitting that row into
#: runs costs 416 placements and finds it.
#:
#: The gap has to clear the widest gap *inside* one mark while staying well under
#: the distance to unrelated residue. Both bounds are measured, and they are far
#: apart:
#:   - Internal: these marks carry detached parts. The travelling bar separates
#:     from the lettering as it sweeps, and the synthetic mark in
#:     tests/test_renderer_watermark.py hangs a vertical rule 50px off its
#:     strokes. Splitting there costs more than it saves - a detached part is
#:     what holds a blob open across the row gaps between strokes, and once the
#:     pieces separate each one falls under _WATERMARK_ANCHOR_MIN_BLOB_SHARE and
#:     none of them seeds.
#:   - External: the residue specks that caused the @example_creator_d failure sat 341px
#:     from the mark.
#: 64 sits above every internal gap measured and five times below the external
#: one. It is not a tuned number; anything in roughly 55-300 behaves identically
#: on both cases.
_WATERMARK_ROW_RUN_GAP = 64
#: A blob has to hold at least this share of the template's population before it
#: is worth testing as that template.
_WATERMARK_ANCHOR_MIN_BLOB_SHARE = 0.30
_WATERMARK_ANCHOR_MIN_BLOB_PIXELS = 60
#: Seeds are deduped at this radius and capped, so a busy frame cannot spawn an
#: unbounded number of tracked placements.
_WATERMARK_SEED_DEDUPE_PIXELS = 6
_WATERMARK_MAX_SEEDS = 8
#: Per-frame wobble searched around a confirmed seed, for encoder jitter.
_WATERMARK_SEED_WOBBLE_PIXELS = 2

_WATERMARK_ZERO_ROW = bytes(_WATERMARK_FRAME_ROW_BYTES)


def _watermark_frame_bits(payload: bytes, frame_index: int) -> int:
    """Read one bit-packed scan frame out of the mask payload."""

    offset = frame_index * _WATERMARK_MASK_FRAME_BYTES
    return int.from_bytes(
        payload[offset : offset + _WATERMARK_MASK_FRAME_BYTES], "big"
    )


def _watermark_frame_rows(payload: bytes, frame_index: int) -> list[int]:
    """Split one frame into per-row integers, MSB = leftmost pixel."""

    base = frame_index * _WATERMARK_MASK_FRAME_BYTES
    rows: list[int] = []
    for row in range(VERTICAL_HEIGHT):
        start = base + row * _WATERMARK_FRAME_ROW_BYTES
        chunk = payload[start : start + _WATERMARK_FRAME_ROW_BYTES]
        rows.append(0 if chunk == _WATERMARK_ZERO_ROW else int.from_bytes(chunk, "big"))
    return rows


def _watermark_anchor_residue(frames: list[int], index: int) -> int:
    """Keep only content that is static now and dark at a distant moment.

    ANDing consecutive frames keeps whatever is pinned to the screen while the
    footage moves. Cancelling what is lit at BOTH distant lags then removes the
    things that are also pinned but permanent - painted court lettering,
    scoreboards, locked-off shots, freeze frames - while leaving a mark that
    simply was not there two seconds earlier or later.

    Requiring dark at *either* lag was tried and is wrong: it loses real marks
    whose screen region happens to be bright at some other moment.
    """

    static = frames[index]
    for offset in range(1, _WATERMARK_STATIC_FRAMES):
        previous = index - offset
        if previous < 0:
            return 0
        static &= frames[previous]
    if not static:
        return 0
    behind = index - _WATERMARK_TRANSIENT_LAG_FRAMES
    ahead = index + _WATERMARK_TRANSIENT_LAG_FRAMES
    # A missing lag counts as dark, so the transient test is simply inactive
    # within one lag of either clip edge rather than rejecting everything there.
    lit_behind = frames[behind] if 0 <= behind < len(frames) else 0
    lit_ahead = frames[ahead] if 0 <= ahead < len(frames) else 0
    return static & ~(lit_behind & lit_ahead)


class SourceMarkUnrepairable(RuntimeError):
    """A detected source watermark survived every tier of the removal ladder.

    Carried as a type rather than inferred from the message, because the two
    callers that need to know - the retry predicate and the source-retirement
    set - would otherwise be matching on prose. Deterministic by nature: the
    same detector over the same footage reaches the same answer, so a retry buys
    a second full attempt and an identical failure.
    """


def _watermark_row_runs(value: int) -> list[tuple[int, int, int]]:
    """Split one residue row into ``(left, right, population)`` runs.

    Bit ``VERTICAL_WIDTH - 1 - x`` is column ``x``, so the most significant bit is
    the leftmost pixel. Runs closer together than ``_WATERMARK_ROW_RUN_GAP`` are
    merged, because the gaps between the letters of one wordmark are small and
    splitting on them would leave every letter its own blob, each too light to
    clear ``_WATERMARK_ANCHOR_MIN_BLOB_SHARE``.

    Walks set bits rather than columns: cost is proportional to the number of
    runs in the row, not to ``VERTICAL_WIDTH``.
    """

    raw: list[tuple[int, int, int]] = []
    remaining = value
    while remaining:
        lowest = remaining & -remaining
        start = lowest.bit_length() - 1
        shifted = remaining >> start
        # shifted ends in a run of ones; adding one carries through exactly that
        # run, so the lowest set bit of the sum sits just past its top.
        boundary = shifted + 1
        length = (boundary & -boundary).bit_length() - 1
        raw.append((VERTICAL_WIDTH - start - length, VERTICAL_WIDTH - 1 - start, length))
        remaining &= ~(((1 << length) - 1) << start)
    # Walking set bits upward walks columns right to left, because the most
    # significant bit is the leftmost pixel. Merging needs them left to right.
    raw.reverse()

    runs: list[tuple[int, int, int]] = []
    for left, right, population in raw:
        if runs and left - runs[-1][1] - 1 <= _WATERMARK_ROW_RUN_GAP:
            previous_left, _previous_right, previous_pop = runs[-1]
            runs[-1] = (previous_left, right, previous_pop + population)
        else:
            runs.append((left, right, population))
    return runs


def _watermark_residue_blobs(residue: int) -> list[tuple[int, int, int, int, int]]:
    """Group lit rows of the residue into coarse blobs.

    Row-interval merging rather than connected components: for a pinned wordmark
    the two agree, and this needs no per-pixel walk.

    Each row contributes one interval *per run* rather than a single interval
    spanning the whole row. One interval per row silently welds anything that
    shares a scanline into the same blob, however far apart, and the placement
    budget then throws the result away - see ``_WATERMARK_ROW_RUN_GAP``.

    Returns ``(population, x0, y0, x1, y1)`` per blob.
    """

    if not residue:
        return []
    open_blobs: list[list[int]] = []
    closed: list[tuple[int, int, int, int, int]] = []
    mask = (1 << VERTICAL_WIDTH) - 1
    for row in range(VERTICAL_HEIGHT):
        shift = (VERTICAL_HEIGHT - 1 - row) * VERTICAL_WIDTH
        value = (residue >> shift) & mask
        if not value:
            continue
        for left, right, population in _watermark_row_runs(value):
            placed = False
            for blob in open_blobs:
                # blob = [pop, x0, y0, x1, y1]
                if row - blob[4] <= 3 and left <= blob[3] + 8 and right >= blob[1] - 8:
                    blob[0] += population
                    blob[1] = min(blob[1], left)
                    blob[3] = max(blob[3], right)
                    blob[4] = row
                    placed = True
                    break
            if not placed and len(open_blobs) < 64:
                open_blobs.append([population, left, row, right, row])
        # Retire blobs that can no longer absorb another row.
        still_open = []
        for blob in open_blobs:
            if row - blob[4] > 3:
                closed.append((blob[0], blob[1], blob[2], blob[3], blob[4]))
            else:
                still_open.append(blob)
        open_blobs = still_open
    closed.extend(
        (blob[0], blob[1], blob[2], blob[3], blob[4]) for blob in open_blobs
    )
    return closed


def _watermark_placement_windows(
    blob: tuple[int, int, int, int, int],
    template: _WatermarkTemplate,
) -> tuple[int, int, int, int] | None:
    """Template origins that could explain this blob, as one interval per axis.

    Works whether the blob is narrower or wider than the template, which matters
    because the residue is usually a partial view of the mark.
    """

    _population, x0, y0, x1, y1 = blob
    low_x, high_x = sorted((x1 - template.width + 1, x0))
    low_y, high_y = sorted((y1 - template.height + 1, y0))
    xa = max(0, low_x - 4)
    xb = min(VERTICAL_WIDTH - template.width, high_x + 4)
    ya = max(0, low_y - 4)
    yb = min(VERTICAL_HEIGHT - template.height, high_y + 4)
    if xa > xb or ya > yb:
        return None
    return xa, xb, ya, yb


def _watermark_iou_at(
    rows: list[int],
    template: _WatermarkTemplate,
    x: int,
    y: int,
    *,
    minimum: float = _WATERMARK_TEMPLATE_MIN_IOU,
) -> float:
    """Exact IoU of the template placed at ``(x, y)``. Metric unchanged.

    Two early exits, both proved rather than heuristic:
      * the union is never smaller than the lit pixels in the window, so
        ``IoU <= population / lit``;
      * the union is never smaller than the template population, so
        ``IoU <= intersection / population``.
    """

    shift = VERTICAL_WIDTH - x - template.width
    if shift < 0 or y < 0 or y + template.height > VERTICAL_HEIGHT:
        return 0.0
    mask = (1 << template.width) - 1
    population = template.population
    # The early exits are only sound relative to the score being asked for.
    # Seeding asks for the core threshold; tracking a confirmed seed asks for
    # the fade threshold, and bailing at the core value there would report 0.0
    # for every fading frame and collapse the growth window onto the core.
    lit_ceiling = int(population / minimum) if minimum > 0 else None
    intersection = 0
    lit = 0
    remaining = population
    need = minimum * population
    for index, row_bits in enumerate(template.row_bits):
        segment = (rows[y + index] >> shift) & mask
        if row_bits:
            intersection += (segment & row_bits).bit_count()
            remaining -= template.row_population[index]
        lit += segment.bit_count()
        if lit_ceiling is not None and lit > lit_ceiling:
            return 0.0
        if intersection + remaining < need:
            return 0.0
    union = population + lit - intersection
    return intersection / union if union else 0.0


def frame_masks_to_spans(
    payload: bytes,
    *,
    width: int,
    height: int,
    start: float,
    end: float,
    envelope: int = _WATERMARK_GLYPH_ENVELOPE_PIXELS,
) -> tuple[FootprintSpan, ...]:
    """One shape per rendered frame, from a full-rate scan of the mark's box.

    These marks are wipe animations: a bar sweeps the band, swapping the
    broadcast text for the creator's, and sweeps back. Measured on a real one it
    reaches 940 px/s against a bar about 10px wide, so the 4fps detection scan
    lands up to 235px apart and cannot follow it. Worse, the union of the bar's
    positions is the whole band, so a scan-rate footprint collapses back into
    painting the band on every frame - exactly what the footprint replaced.

    Refining at the render's own rate is affordable only because the box is
    already known: 345 frames of a 460x140 box measured 1.69s, against 1.05s for
    the 23 whole frames the 4fps scan of the same window costs. Scanning whole
    frames at this rate would not be.

    ``payload`` is one byte per pixel, non-zero where lit, frames back to back.
    A trailing partial frame is dropped rather than padded.
    """

    pixels = width * height
    if pixels <= 0 or end <= start:
        return ()
    frames = len(payload) // pixels
    if frames <= 0:
        return ()
    step = (end - start) / frames
    spans: list[FootprintSpan] = []
    for index in range(frames):
        base = index * pixels
        seeds = [
            bytearray(
                1 if payload[base + row * width + column] else 0
                for column in range(width)
            )
            for row in range(height)
        ]
        if envelope > 0:
            rows, _population = _dilate_watermark_seeds(
                seeds, box_width=width, box_height=height
            )
        else:
            rows = tuple(bytes(row) for row in seeds)
        spans.append(
            FootprintSpan(
                start=start + index * step,
                # The last span ends exactly on the window, not a float sum of
                # steps, so the timeline tiles what it was measured over.
                end=end if index == frames - 1 else start + (index + 1) * step,
                rows=rows,
            )
        )
    return tuple(spans)


@dataclass(frozen=True, slots=True)
class _SourceMarkCover:
    """Where a removed mark sat, and for how long, in the 1080x1920 fit."""

    x: int
    y: int
    width: int
    height: int
    start: float
    end: float


def source_mark_cover(
    regions: "Sequence[_WatermarkCleanupRegion]",
    *,
    fit_width: int,
    fit_height: int,
    max_share: float,
) -> _SourceMarkCover | None:
    """The rectangle our own mark must fill to stand in for the source's.

    The union of every detected box, over the union of their windows. A mark
    that travels is covered everywhere it went, which is the same envelope the
    repair already paints - so the cover can never be smaller than the damage it
    is there to hide, which is the only property that makes an imperfect repair
    safe to ship.

    ``max_share`` is of the frame's *area*, not one dimension. What makes a
    plate intrusive is how much picture it takes in both directions at once, and
    a bound per dimension would wave through a band across the whole frame.
    """

    if not regions or fit_width <= 0 or fit_height <= 0 or max_share <= 0:
        return None

    left = max(min(region.x_position for region in regions), 0)
    top = max(min(region.y_position for region in regions), 0)
    right = min(max(region.x_position + region.width for region in regions), fit_width)
    bottom = min(
        max(region.y_position + region.height for region in regions), fit_height
    )

    width = right - left
    height = bottom - top
    if width <= 0 or height <= 0:
        return None
    if width * height > max_share * fit_width * fit_height:
        return None

    return _SourceMarkCover(
        x=left,
        y=top,
        width=width,
        height=height,
        start=min(region.start for region in regions),
        end=max(region.end for region in regions),
    )


def frame_crop_clearing(
    regions: "Sequence[_WatermarkCleanupRegion]",
    *,
    source_width: int,
    source_height: int,
    max_share: float,
) -> tuple[int, int, int, int] | None:
    """A crop that leaves every detected mark outside the frame, or None.

    Ranked between the two things already here: below moving the edit window,
    which costs nothing at all, and above repairing, which invents pixels and
    erases whatever shares the mask. A mark sitting in a sliver at one edge can
    simply be framed out - those pixels never reach the delivered video, so
    there is no fill to judge and nothing left for a verifier to miss.

    This is not the cut that was already rejected. Cutting the mark's *span*
    removes footage the viewer came for; this removes a strip of frame the
    creator's own tag was sitting in, which on the measured source also carried
    the broadcast scoreboard.

    ``max_share`` bounds how much of a dimension may go, because cropping far
    enough is always possible and past some point a visible repair is the better
    edit. Returns ``(x, y, width, height)`` in source pixels.
    """

    if not regions or source_width <= 0 or source_height <= 0:
        return None

    left = min(region.x_position for region in regions)
    right = max(region.x_position + region.width for region in regions)
    top = min(region.y_position for region in regions)
    bottom = max(region.y_position + region.height for region in regions)

    # Every rectangle is rounded to even sides, and always away from the mark.
    # H.264 refuses odd dimensions, and left to itself the encoder rounded a
    # 1213px crop to 1212 - safely, that time. Rounding the other way would
    # leave a row of the mark in frame, and nothing downstream would notice,
    # because the detector does not run again after the crop.
    def _down(value: int) -> int:
        return value - (value % 2)

    def _up(value: int) -> int:
        return value + (value % 2)

    # Each candidate is the span eaten, the dimension it is eaten from, and the
    # rectangle that survives.
    candidates = (
        (source_height - top, source_height, (0, 0, _down(source_width), _down(top))),
        (bottom, source_height, (0, _up(bottom), _down(source_width),
                                 _down(source_height - _up(bottom)))),
        (source_width - left, source_width, (0, 0, _down(left), _down(source_height))),
        (right, source_width, (_up(right), 0, _down(source_width - _up(right)),
                               _down(source_height))),
    )
    best: tuple[int, tuple[int, int, int, int]] | None = None
    for cost, dimension, rect in candidates:
        if cost <= 0 or cost > max_share * dimension:
            continue
        _x, _y, width, height = rect
        if width <= 0 or height <= 0:
            continue
        if best is None or cost < best[0]:
            best = (cost, rect)
    return best[1] if best is not None else None


def _watermark_glyph_seeds(
    template: _WatermarkTemplate,
    *,
    seed_x: int,
    seed_y: int,
    box_x: int,
    box_y: int,
    box_width: int,
    box_height: int,
    frame_rows: list[int] | None,
    fully_drawn: bool,
) -> list[bytearray]:
    """The mark's own strokes inside the repair box on ONE scan frame.

    The box is slack around the mark, so repairing all of it also repairs
    whatever else happens to share it - a broadcast scoreboard clears the same
    luma threshold the scan uses, and gets painted out with the mark. The
    template is the only thing that knows which pixels belong to the mark, so
    the shape starts as the template placed where it actually matched.

    ``fully_drawn`` is the frame's own verdict from the core IoU bar. On a frame
    that cleared it the whole stored shape IS the mark and is taken whole, which
    is the shape the detection asserted and leaves no room to erode it. On a
    weaker frame the mark is mid-animation and only part of the stored shape is
    actually on screen, so the template is intersected with what the scan found
    lit: a glyph not yet typed, or already erased, is not there to repair.
    """

    offset_x = seed_x - box_x
    offset_y = seed_y - box_y

    def lit(column: int, row_index: int) -> bool:
        if frame_rows is None:
            return False
        source_y = box_y + row_index
        if source_y < 0 or source_y >= len(frame_rows):
            return False
        shift = VERTICAL_WIDTH - 1 - (box_x + column)
        if shift < 0:
            return False
        return bool((frame_rows[source_y] >> shift) & 1)

    seeds = [bytearray(box_width) for _ in range(box_height)]
    for row_index, template_row in enumerate(template.rows):
        y = offset_y + row_index
        if y < 0 or y >= box_height:
            continue
        row = seeds[y]
        for column, value in enumerate(template_row):
            x = offset_x + column
            if not value or not 0 <= x < box_width:
                continue
            if fully_drawn or lit(x, y):
                row[x] = 1

    # The mark's trailing element - a cursor bar on this creator's tag - sits
    # beyond the stored wordmark and is not in a template captured from a
    # fully-drawn frame, so the shape alone leaves it behind. It cannot be
    # templated either: alone it falls under the template population floor, and
    # widened enough to clear it, it is a solid block the density guard refuses.
    # Its position is a fact about the tag's layout, so the zone past the
    # wordmark contributes whatever this frame actually had lit there. Only lit
    # pixels join the shape, so an empty zone adds nothing.
    zone_left = max(0, offset_x + template.width)
    if frame_rows is not None and zone_left < box_width:
        for row_index in range(box_height):
            row = seeds[row_index]
            for column in range(zone_left, box_width):
                if lit(column, row_index):
                    row[column] = 1
    return seeds


def _dilate_watermark_seeds(
    seeds: list[bytearray],
    *,
    box_width: int,
    box_height: int,
) -> tuple[tuple[bytes, ...], int]:
    """Grow a finished shape by ``_WATERMARK_GLYPH_ENVELOPE_PIXELS``.

    Dilation is the last operation, never applied to the template up front:
    growing the template before anything else is added would let the envelope
    decide what counts as the mark, and the fringe allowance has to apply to the
    finished shape or sub-threshold pixels around every stroke go unrepaired and
    read as a faint outline the verifier could never catch - it shares the
    threshold.
    """

    radius = _WATERMARK_GLYPH_ENVELOPE_PIXELS
    rows = [bytearray(box_width) for _ in range(box_height)]
    for seed_row_index, seed_row in enumerate(seeds):
        for column, value in enumerate(seed_row):
            if not value:
                continue
            for dy in range(-radius, radius + 1):
                y = seed_row_index + dy
                if y < 0 or y >= box_height:
                    continue
                span = radius - abs(dy)
                low = max(0, column - span)
                high = min(box_width - 1, column + span)
                if low > high:
                    continue
                target = rows[y]
                for x in range(low, high + 1):
                    target[x] = 1
    population = sum(sum(row) for row in rows)
    return tuple(bytes(row) for row in rows), population


def _watermark_glyph_footprint(
    template: _WatermarkTemplate,
    *,
    seed_x: int,
    seed_y: int,
    box_x: int,
    box_y: int,
    box_width: int,
    box_height: int,
    rows_for: Callable[[int], list[int]] | None = None,
    first_index: int = 0,
    last_index: int = -1,
    scores: list[float] | None = None,
    start: float = 0.0,
    end: float = 0.0,
    frame_count: int = 0,
) -> tuple[tuple[bytes, ...] | None, tuple[FootprintSpan, ...] | None]:
    """The mark's own strokes inside the repair box, as a union and over time.

    The union is the bound: it is what a caller that cannot vary a mask per
    frame must repair, and no slice of the timeline may exceed it. The timeline
    tiles ``start``..``end`` and says what the mark actually covered in each
    slice, which on an animated mark is a small fraction of the union for most
    of the window.

    Each slice unions the scan frames whose sample instants bracket it. A 4fps
    scan cannot resolve what the mark does between two samples, but a typing or
    erasing animation only ever moves between the two states it is sampled in,
    so the pair covers every intermediate one. The slack at the two ends reaches
    a frame further out, which is exactly the boundary the pad exists for.

    Returns ``(None, None)`` whenever the union would not be a usable shape, and
    the caller then repairs the whole box exactly as before.
    """

    if box_width <= 0 or box_height <= 0:
        return None, None

    cache: dict[int, list[bytearray]] = {}

    def seeds_at(index: int) -> list[bytearray]:
        found = cache.get(index)
        if found is None:
            found = _watermark_glyph_seeds(
                template,
                seed_x=seed_x,
                seed_y=seed_y,
                box_x=box_x,
                box_y=box_y,
                box_width=box_width,
                box_height=box_height,
                frame_rows=None if rows_for is None else rows_for(index),
                # No scores means no per-frame verdict is available, so every
                # frame is read as fully drawn and the shape is the union the
                # whole window used to get.
                fully_drawn=(
                    scores is None
                    or index >= len(scores)
                    or scores[index] >= _WATERMARK_TEMPLATE_MIN_IOU
                ),
            )
            cache[index] = found
        return found

    def union_over(low: int, high: int) -> list[bytearray]:
        merged = [bytearray(box_width) for _ in range(box_height)]
        for index in range(low, high + 1):
            for row_index, row in enumerate(seeds_at(index)):
                target = merged[row_index]
                for column, value in enumerate(row):
                    if value:
                        target[column] = 1
        return merged

    if rows_for is None or last_index < first_index:
        # Nothing to consult, so the stored shape is the whole answer. This is
        # the caller that scans no frames at all, not a frame that is dark.
        rows, population = _dilate_watermark_seeds(
            _watermark_glyph_seeds(
                template,
                seed_x=seed_x,
                seed_y=seed_y,
                box_x=box_x,
                box_y=box_y,
                box_width=box_width,
                box_height=box_height,
                frame_rows=None,
                fully_drawn=True,
            ),
            box_width=box_width,
            box_height=box_height,
        )
        return (rows, None) if _watermark_footprint_is_a_shape(
            population, box_width=box_width, box_height=box_height
        ) else (None, None)

    rows, population = _dilate_watermark_seeds(
        union_over(first_index, last_index),
        box_width=box_width,
        box_height=box_height,
    )
    if not _watermark_footprint_is_a_shape(
        population, box_width=box_width, box_height=box_height
    ):
        return None, None

    if end <= start:
        return rows, None
    # One slice per scan frame in the window, with the pad folded into the two
    # outermost slices so the timeline tiles the region exactly. Interior edges
    # that fall outside the region are dropped rather than clamped, so the
    # slices stay strictly increasing whatever the pad and the clamps did.
    edges = [start]
    for index in range(first_index + 1, last_index + 1):
        edge = index / _WATERMARK_SCAN_FPS
        if edges[-1] < edge < end:
            edges.append(edge)
    edges.append(end)
    spans: list[FootprintSpan] = []
    limit = max(0, frame_count - 1)
    for slice_start, slice_end in zip(edges, edges[1:]):
        low = min(limit, max(0, math.floor(slice_start * _WATERMARK_SCAN_FPS)))
        high = min(limit, max(low, math.ceil(slice_end * _WATERMARK_SCAN_FPS)))
        sliced, _population = _dilate_watermark_seeds(
            union_over(low, high),
            box_width=box_width,
            box_height=box_height,
        )
        spans.append(
            FootprintSpan(start=slice_start, end=slice_end, rows=sliced)
        )
    return rows, tuple(spans) or None


def _watermark_footprint_is_a_shape(
    population: int,
    *,
    box_width: int,
    box_height: int,
) -> bool:
    """Reject a footprint that is empty or effectively the box it replaces."""

    if not population:
        return False
    # Effectively the whole box; a footprint would buy nothing and the rectangle
    # is the better-understood behaviour.
    return population <= _WATERMARK_GLYPH_MAX_BOX_SHARE * box_width * box_height


def _merge_watermark_footprints(
    first: "_WatermarkCleanupRegion",
    second: "_WatermarkCleanupRegion",
    *,
    left: int,
    top: int,
    width: int,
    height: int,
) -> tuple[bytes, ...] | None:
    """Blit both regions' shapes into the merged box and OR them.

    A region without a shape means "repair everything here", so it has to win:
    keeping the other region's shape would leave the shapeless one's mark
    behind.
    """

    if first.footprint is None or second.footprint is None:
        return None
    rows = [bytearray(width) for _ in range(height)]
    for region in (first, second):
        assert region.footprint is not None
        offset_x = region.x_position - left
        offset_y = region.y_position - top
        for row_index, source_row in enumerate(region.footprint):
            y = offset_y + row_index
            if y < 0 or y >= height:
                continue
            target = rows[y]
            for column, value in enumerate(source_row):
                x = offset_x + column
                if value and 0 <= x < width:
                    target[x] = 1
    if not any(any(row) for row in rows):
        return None
    return tuple(bytes(row) for row in rows)


def _blit_footprint(
    target: list[bytearray],
    source: tuple[bytes, ...],
    *,
    offset_x: int,
    offset_y: int,
    width: int,
    height: int,
) -> None:
    """OR one shape into another at a pixel offset, clipping to the target."""

    for row_index, source_row in enumerate(source):
        y = offset_y + row_index
        if y < 0 or y >= height:
            continue
        row = target[y]
        for column, value in enumerate(source_row):
            x = offset_x + column
            if value and 0 <= x < width:
                row[x] = 1


def _clip_footprint_timeline(
    timeline: tuple[FootprintSpan, ...] | None,
    *,
    start: float,
    end: float,
) -> tuple[FootprintSpan, ...] | None:
    """Re-tile a timeline onto a window that moved or was clamped.

    Slices outside the new window go; the two that survive at its edges stretch
    to reach it. Holding the outermost shape over the trimmed edge is the same
    reading the boundary pad already takes - a mark a fraction of a scan period
    outside the window looks like it does at the edge of it.
    """

    if timeline is None or end <= start:
        return None
    clipped = [
        FootprintSpan(
            start=max(start, span.start),
            end=min(end, span.end),
            rows=span.rows,
        )
        for span in timeline
        if span.end > start and span.start < end
    ]
    if not clipped:
        return None
    clipped[0] = replace(clipped[0], start=start)
    clipped[-1] = replace(clipped[-1], end=end)
    return tuple(span for span in clipped if span.end > span.start) or None


def _merge_watermark_footprint_timelines(
    first: "_WatermarkCleanupRegion",
    second: "_WatermarkCleanupRegion",
    *,
    left: int,
    top: int,
    width: int,
    height: int,
    start: float,
    end: float,
) -> tuple[FootprintSpan, ...] | None:
    """Re-slice two timelines onto the merged box and window.

    A region contributes nothing outside its own window, which is what makes
    the merge honest: where only one of the two placements was on screen, only
    that one's shape is repaired.
    """

    if first.footprint_timeline is None or second.footprint_timeline is None:
        return None
    edges = {start, end}
    for region in (first, second):
        for span in region.footprint_timeline or ():
            edges.update((span.start, span.end))
    ordered = sorted(edge for edge in edges if start <= edge <= end)
    spans: list[FootprintSpan] = []
    for slice_start, slice_end in zip(ordered, ordered[1:]):
        if slice_end <= slice_start:
            continue
        middle = (slice_start + slice_end) / 2
        rows = [bytearray(width) for _ in range(height)]
        for region in (first, second):
            for span in region.footprint_timeline or ():
                if span.start <= middle < span.end:
                    _blit_footprint(
                        rows,
                        span.rows,
                        offset_x=region.x_position - left,
                        offset_y=region.y_position - top,
                        width=width,
                        height=height,
                    )
                    break
        spans.append(
            FootprintSpan(
                start=slice_start,
                end=slice_end,
                rows=tuple(bytes(row) for row in rows),
            )
        )
    if not spans or not any(
        any(any(row) for row in span.rows) for span in spans
    ):
        return None
    return tuple(spans)


def _watermark_box_population(
    rows: list[int],
    *,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
) -> int:
    """Lit mask pixels inside a half-open box of one scan frame.

    Growth's second question. The template answers "is the mark drawn here";
    this answers "is anything still lit where the mark was", which is the only
    signal that survives an animation phase the stored shape cannot describe.
    """

    width = x1 - x0
    if width <= 0 or y1 <= y0:
        return 0
    shift = VERTICAL_WIDTH - x1
    if shift < 0:
        return 0
    mask = (1 << width) - 1
    return sum(((rows[y] >> shift) & mask).bit_count() for y in range(y0, y1))


"""Samples per second for the motion scan. Fast enough to distinguish a rally
from a still crowd shot, coarse enough that the scan costs a fraction of a
render."""
_MOTION_SAMPLE_RATE = 4
# The top band must be this much quieter than the bottom before the tag moves
# off its house position, so it does not wander between videos over noise.
_MARK_ANCHOR_MOVE_RATIO = 0.6
_MOTION_YAVG_PATTERN = re.compile(r"lavfi\.signalstats\.YAVG=([0-9.]+)")
# Mirrors CHANNEL_MARK_SECONDS in watermark/src/editTiming.ts, which is itself
# derived from the sign-off asset: 286 frames of a 60fps master. Written as the
# division rather than 4.767 so the two figures that actually moved are visible
# here, and pinned by tests/test_channel_mark_duration_coupling.py.
#
# Only used to size the search for a quiet moment to put the mark on. Left at
# the old flat 4 it would pick the quietest four seconds and then play a mark
# three quarters of a second longer over whatever followed.
_CHANNEL_MARK_SECONDS = 286 / 60
# Fraction of source height sampled at each edge when choosing which band the
# tag sits on. Roughly the depth the tag plus its padding occupies.
_MARK_BAND_FRACTION = 0.08
# Mirrors ALCARAZ_EDIT_FPS in watermark/src/AlcarazEdit.tsx. Only used to turn
# a chosen moment into a frame number; the composition remains the authority.
# The two must move together - this one decides which frame the sign-off starts
# on and that one decides how long a frame is, so a mismatch places the tag at
# the wrong moment on every video without failing anything. Pinned by
# tests/test_render_fps_coupling.py.
_RENDER_FPS = 30


def output_motion_series(
    source_motion: Sequence[float],
    *,
    source_sample_rate: float,
    clips: Sequence[Mapping[str, Any]],
    fps: float,
) -> list[float]:
    """Re-express a source motion profile along the edit's own timeline.

    ``source_motion`` is sampled uniformly across the source at
    ``source_sample_rate`` samples per second. The edit reorders, trims and
    retimes that source, so a given output frame can show any part of it — and
    a sped-up clip walks through the source faster than the clock. Walking the
    clip plan gives one energy value per output frame, which is the space the
    tag actually has to be placed in.
    """

    if not source_motion or source_sample_rate <= 0 or fps <= 0:
        return []

    series: list[float] = []
    for source_time in output_source_times(clips, fps):
        index = int(source_time * source_sample_rate)
        if 0 <= index < len(source_motion):
            series.append(float(source_motion[index]))
        else:
            series.append(float(source_motion[-1]))
    return series


def output_source_times(
    clips: Sequence[Mapping[str, Any]],
    fps: float,
) -> list[float]:
    """Source timestamp shown at each output frame, following the clip plan."""

    if fps <= 0:
        return []

    times: list[float] = []
    for clip in clips:
        start = float(clip["startInSeconds"])
        end = float(clip["endInSeconds"])
        rate = float(clip.get("playbackRate", 1.0)) or 1.0
        output_frames = max(1, round(((end - start) / rate) * fps))
        for frame in range(output_frames):
            times.append(start + (frame / fps) * rate)
    return times


def choose_mark_anchor(*, top_energy: float, bottom_energy: float) -> str:
    """Pick the edge of the picture the sign-off tag should sit on.

    Bottom is the house position, so the top has to be clearly quieter before
    the tag moves — a small difference is noise, and a mark that wanders
    between videos for no visible reason looks like a bug rather than a
    decision. The threshold is relative, because absolute busyness varies with
    how bright and contrasty a source is.
    """

    if bottom_energy <= 0 and top_energy <= 0:
        return "bottom"
    return "top" if top_energy < bottom_energy * _MARK_ANCHOR_MOVE_RATIO else "bottom"


def quietest_window_start(
    motion: Sequence[float],
    window: int,
) -> int:
    """First index of the calmest run of ``window`` samples.

    Scored on the mean over the whole window, not on any single sample, so a
    one-frame lull inside otherwise busy footage cannot win: the tag has to sit
    somewhere that stays calm for as long as it is on screen.
    """

    if window <= 0 or len(motion) < window:
        return 0

    running = sum(motion[:window])
    best_total = running
    best_start = 0
    for start in range(1, len(motion) - window + 1):
        running += motion[start + window - 1] - motion[start - 1]
        if running < best_total:
            best_total = running
            best_start = start
    return best_start


class VideoRenderService:
    """Render CreativeBrief supercuts into local MP4s via self-hosted Remotion."""

    def __init__(
        self,
        settings: Settings | None = None,
        client: httpx.AsyncClient | None = None,
        inpainting_adapter: ProPainterAdapter | None = None,
        source_loader: (
            Callable[[SourceVideoAsset, Path], Awaitable[None]] | None
        ) = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._client = client or httpx.AsyncClient(timeout=self.settings.request_timeout_seconds)
        self._owns_client = client is None
        self._source_loader = source_loader
        # Set per render_video call; empty for every render nobody has reviewed.
        self._reviewer_watermark_intervals: tuple[tuple[float, float], ...] = ()
        self._gpu_tunnel = (
            GpuTunnelService(self.settings)
            if self.settings.gpu_tunnel_enabled
            else None
        )
        remote_inpainting_client = (
            RemoteGpuInpaintingClient(
                self.settings,
                self._client,
                tunnel=self._gpu_tunnel,
            )
            if self.settings.video_inpainting_backend == "propainter_remote"
            else None
        )
        if inpainting_adapter is not None:
            self._inpainting_adapter = inpainting_adapter
        elif self.settings.video_inpainting_backend == "vsr_local":
            self._inpainting_adapter = VsrLocalAdapter(self.settings)
        elif self.settings.video_inpainting_backend == "clean_plate_local":
            self._inpainting_adapter = CleanPlateLocalAdapter(self.settings)
        else:
            self._inpainting_adapter = ProPainterAdapter(
                self.settings,
                remote_client=remote_inpainting_client,
            )

    async def __aenter__(self) -> "VideoRenderService":
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the owned HTTP client."""

        if self._gpu_tunnel is not None:
            await self._gpu_tunnel.aclose()
        if self._owns_client:
            await self._client.aclose()

    async def render_video(
        self,
        brief: CreativeBrief,
        *,
        run_dir: Path | str | None = None,
        destination_platform: Platform | None = None,
        reviewer_watermark_intervals: Sequence[tuple[float, float]] = (),
    ) -> RenderedAsset:
        """Validate a CreativeBrief and render it into a local MP4.

        reviewer_watermark_intervals carries rendered-timeline spans a human
        reviewer reported after watching this exact cut. They override the
        configured cleanup-account gate: a person who has watched the video and
        named the seconds is better evidence that a mark is there than an
        account's presence in a config list.
        """

        self._reviewer_watermark_intervals = tuple(reviewer_watermark_intervals)
        self._validate_brief_for_render(brief)
        phase_timer = _RenderPhaseTimer("source_acquisition")
        render_id = f"mock-render-{uuid4().hex[:12]}"
        if self.settings.use_mock_renderer:
            await asyncio.sleep(1)
            mock_root = self.settings.render_output_dir.expanduser()
            if mock_root.is_symlink():
                raise ValueError("render output directory must not be a symlink")
            output_root = mock_root.resolve()
            mock_parent = Path(run_dir).expanduser() if run_dir is not None else output_root
            if mock_parent.is_symlink():
                raise ValueError("render run directory must not be a symlink")
            mock_dir = mock_parent.resolve() / render_id
            if not mock_dir.is_relative_to(output_root):
                raise ValueError("render run directory escapes the configured output root")
            mock_dir.mkdir(parents=True, exist_ok=True)
            mock_dir.chmod(0o700)
            mock_path = (mock_dir / f"{render_id}.mp4").resolve()
            self._write_mock_output(mock_path)
            return RenderedAsset(
                provider=self.settings.render_provider,
                render_id=render_id,
                output_path=str(mock_path),
                content_sha256=sha256_file(mock_path),
                phase_timings=phase_timer.snapshot(),
            )

        render_id = f"remotion-{uuid4().hex[:12]}"
        raw_output_root = self.settings.render_output_dir.expanduser()
        if raw_output_root.is_symlink():
            raise ValueError("render output directory must not be a symlink")
        output_root = raw_output_root.resolve()
        requested_work_dir = (
            Path(run_dir).expanduser() / render_id
            if run_dir is not None
            else output_root / render_id
        )
        if requested_work_dir.is_symlink():
            raise ValueError("render work directory must not be a symlink")
        work_dir = requested_work_dir.resolve()
        if not work_dir.is_relative_to(output_root):
            raise ValueError("render work directory escapes the configured output root")
        work_dir.mkdir(parents=True, exist_ok=True)
        work_dir.chmod(0o700)
        output_path = work_dir / f"{render_id}.mp4"
        source_path = work_dir / "source.mp4"
        inpainted_source_path = work_dir / "source.inpainted.mp4"
        cropped_source_path = work_dir / "source.cropped.mp4"
        transcoded_source_path = work_dir / "source.h264.mp4"
        upscaled_source_path = work_dir / "source.upscaled.mp4"
        job_path = work_dir / "job.json"
        render_clips = tuple(brief.clips)
        render_duration_seconds = sum(clip.duration_seconds for clip in render_clips)
        processing_notes: list[str] = []
        watermark_repair_qa = None
        watermark_qa_preview_paths: list[str] = []
        source_mark_repair_attempted = False
        failure_kind = "source_access"

        try:
            if self._source_loader is None:
                downloader = SourceDownloadService(
                    settings=self.settings,
                    client=self._client,
                )
                await downloader.download_source_video(brief.source, source_path)
            else:
                await self._source_loader(brief.source, source_path)
                if (
                    source_path.is_symlink()
                    or not source_path.is_file()
                    or source_path.stat().st_size <= 0
                ):
                    raise ValueError("source loader produced no safe media file")
                source_path.chmod(0o600)
            phase_timer.begin("source_preparation")
            failure_kind = "source_processing"
            source_media = await probe_media_file(source_path, self.settings)
            render_source_path = source_path
            if source_media.video_codec != _RENDERABLE_SOURCE_CODEC:
                original_codec = source_media.video_codec
                await self._transcode_source_for_renderer(
                    source_path,
                    transcoded_source_path,
                    source_codec=original_codec,
                )
                render_source_path = transcoded_source_path
                source_media = await probe_media_file(
                    render_source_path,
                    self.settings,
                )
                processing_notes.append(
                    f"Re-encoded the {original_codec.upper()} source to H.264 so "
                    "the renderer could decode every frame."
                )

            source_mark_cover_region: "_SourceMarkCover | None" = None
            # Which rung of the ladder dealt with the mark. None stays None when
            # no mark was found, and that distinction is load-bearing: the
            # auto-approval downstream keys on "a mark was found and avoided
            # without inventing anything", never on "nothing was found".
            mark_resolution: str | None = None
            channel_mark_covers = False
            phase_timer.begin("watermark")
            if self._should_clean_source_watermark(brief):
                # The heaviest step in the whole chain and the first one: an
                # ffmpeg per-pixel mask pass over every frame, on a 120s budget.
                # It ran before the lock was taken at all, so two routes
                # reaching it together each blew the budget and both lost their
                # candidate - 11 of the first 24 render failures were this scan
                # timing out, against 8 for the Remotion render it was mistaken
                # for. Held around the spawn as well as the wait, so the budget
                # measures the scan rather than the queue in front of it.
                source_regions, narrowed_scan_note = (
                    await self._scan_source_watermark_regions(
                        source_path,
                        brief=brief,
                        source_account=brief.source.origin_account,
                        duration_seconds=source_media.duration_seconds,
                    )
                )
                if narrowed_scan_note is not None:
                    processing_notes.append(narrowed_scan_note)

                # Prefer moving the edit off the mark to painting over it. The
                # mask is a bounding rectangle, so a repair erases whatever
                # shares the box - a scoreboard, measurably - and fills it with
                # invented pixels. A shifted window carries no such cost: those
                # frames never had the mark on them.
                if source_regions:
                    shift = self._clean_window_shift(
                        render_clips,
                        source_regions,
                        brief=brief,
                        duration_seconds=source_media.duration_seconds,
                    )
                    if shift:
                        render_clips = tuple(
                            clip.model_copy(
                                update={
                                    "start_time": clip.start_time + shift,
                                    "end_time": clip.end_time + shift,
                                }
                            )
                            for clip in render_clips
                        )
                        source_regions = ()
                        mark_resolution = "shifted"
                        processing_notes.append(
                            f"Moved the edit {abs(shift):.2f}s "
                            f"{'later' if shift > 0 else 'earlier'} onto footage the "
                            "source mark never covered, instead of repairing it."
                        )
                    else:
                        # No shift of the whole edit clears the mark, which
                        # happens whenever the mark sits far enough inside the
                        # scanned range. The choice left is a shorter clean edit
                        # or a repair over live footage, and the repair is the
                        # worse of the two when the mark is on a moving subject:
                        # measured on @example_creator_c, it erased a player's legs while
                        # the same source held an unmarked 14.4s run needing no
                        # reconstruction at all. Still only a preference - the
                        # repair and the crop are both still below this.
                        trimmed = self._clean_window_trim(
                            render_clips,
                            source_regions,
                            brief=brief,
                            duration_seconds=source_media.duration_seconds,
                        )
                        if trimmed is not None:
                            start, end = trimmed
                            was = sum(
                                clip.duration_seconds for clip in render_clips
                            )
                            render_clips = (
                                render_clips[0].model_copy(
                                    update={"start_time": start, "end_time": end}
                                ),
                            )
                            source_regions = ()
                            mark_resolution = "trimmed"
                            processing_notes.append(
                                f"Trimmed the edit from {was:.1f}s to "
                                f"{end - start:.1f}s onto footage the source mark "
                                "never covered, instead of repairing it."
                            )

                # What our own mark would have to fill to stand in for the
                # source's. Computed before any tier clears the regions, because
                # every tier below consumes them.
                removal_grant = self._source_watermark_removal_grant(
                    brief,
                    destination_platform=destination_platform,
                )
                source_mark_cover_region = (
                    source_mark_cover(
                        source_regions,
                        fit_width=_FIT_WIDTH,
                        fit_height=_FIT_HEIGHT,
                        max_share=effective_source_mark_cover_share(self.settings),
                    )
                    if removal_grant is not None
                    else None
                )

                inpainting_regions = self._source_inpainting_regions(
                    source_regions,
                    source_width=source_media.width,
                    source_height=source_media.height,
                )
                if inpainting_regions and source_mark_refinement_enabled(self.settings):
                    # These marks are wipe animations and the 4fps detection
                    # scan cannot follow the bar. Refining costs a second pass
                    # over the box alone, which is why it is affordable at all.
                    inpainting_regions = await self._refine_region_footprints(
                        render_source_path, inpainting_regions
                    )
                inpainting_grant = (
                    removal_grant
                    if self.settings.video_inpainting_backend
                    in REPAIRING_INPAINTING_BACKENDS
                    and watermark_repair_backend_allowed(self.settings)
                    else None
                )
                inpainting_backend_label = {
                    "vsr_local": "VSR",
                    "clean_plate_local": "clean-plate",
                }.get(self.settings.video_inpainting_backend, "ProPainter")
                repair_failure: str | None = None
                if (
                    source_regions
                    and strict_watermark_quality(self.settings)
                    and not watermark_repair_backend_allowed(self.settings)
                ):
                    repair_failure = (
                        "strict watermark quality permits only the clean-plate "
                        "repair backend"
                    )

                # Repairing outranks cropping. A crop is a permanent change to
                # the framing of every frame, including all the ones the mark was
                # never on; a repair costs only the rectangle the mark was
                # already using, and whatever it cannot clean, our own mark goes
                # on to cover. That cover is also what lets the repair be judged
                # on whether the mark is gone rather than on whether the fill
                # underneath would survive being looked at.
                if source_regions and inpainting_regions and inpainting_grant is not None:
                    # Taken for the repair for the same reason the upscale
                    # rescue below takes it, and it now matters more: a
                    # clean-plate pass is ~12 minutes of every core on the same
                    # box the other route renders on. Unlocked, it does not
                    # overrun its own budget - it overruns the other route's,
                    # and the render that dies is the one doing no expensive
                    # work. Around the repair only, so the scan, the transcode
                    # and the crop stay parallel.
                    source_mark_repair_attempted = True
                    async with self._remotion_lock():
                        outcome = await self._inpainting_adapter.process_asset(
                            source_path,
                            inpainted_source_path,
                            inpainting_regions,
                            fps=source_media.fps,
                            duration_seconds=source_media.duration_seconds,
                            frame_width=source_media.width,
                            frame_height=source_media.height,
                            work_dir=work_dir,
                            authorization_reference=inpainting_grant.grant_id,
                            damage_tolerated=source_mark_cover_region is not None,
                        )
                    missing_strict_qa = (
                        outcome.applied
                        and strict_watermark_quality(self.settings)
                        and (
                            outcome.repair_qa is None
                            or outcome.repair_qa.profile != "strict"
                        )
                    )
                    if missing_strict_qa:
                        repair_failure = (
                            "strict watermark quality requires complete independent "
                            "repair QA evidence"
                        )
                    elif outcome.applied and outcome.output_path is not None:
                        mark_resolution = "repaired"
                        watermark_repair_qa = outcome.repair_qa
                        watermark_qa_preview_paths = [
                            str(path) for path in outcome.qa_preview_paths
                        ]
                        render_source_path = outcome.output_path
                        source_media = await probe_media_file(
                            render_source_path,
                            self.settings,
                        )
                        source_regions = ()
                        if outcome.requires_opaque_cover:
                            # The repair only passed its subject test because
                            # this plate was promised. Painting a transparent
                            # mark here instead would ship the damage the test
                            # agreed to ignore.
                            channel_mark_covers = True
                            processing_notes.append(
                                "Repaired the source mark and put the channel "
                                "mark on an opaque plate over it, because the "
                                "repair disturbed the subject only underneath "
                                "that plate."
                            )
                        elif outcome.introduced_darkness is None:
                            processing_notes.append(
                                "Repaired the source mark cleanly and put the "
                                "channel mark in its place."
                            )
                        else:
                            channel_mark_covers = True
                            processing_notes.append(
                                "Repaired the source mark with "
                                f"{outcome.introduced_darkness:.1%} of the region "
                                "left darker than the source, and covered the "
                                "remainder with the channel mark."
                            )
                        processing_notes.append(
                            f"Applied rights-gated {inpainting_backend_label} inpainting to "
                            f"{len(inpainting_regions)} bounded source region(s)."
                        )
                        processing_notes.append(
                            f"{inpainting_backend_label} licence basis: "
                            f"{self._inpainting_licence_reference()}."
                        )
                    else:
                        # No longer fatal on its own. Losing a strip of frame
                        # beats losing the candidate, so the crop gets its turn.
                        repair_failure = outcome.fallback_reason

                # Last resort: if every mark sits in a sliver at one edge, frame
                # it out. Those pixels never reach the delivered video, so there
                # is no invented fill to judge - but the strip goes from every
                # frame, including all the ones that never carried a mark.
                if source_regions and removal_grant is not None:
                    crop = await self._frame_out_source_mark(
                        render_source_path,
                        cropped_source_path,
                        source_regions,
                        source_width=source_media.width,
                        source_height=source_media.height,
                    )
                    if crop is not None:
                        render_source_path = cropped_source_path
                        source_media = await probe_media_file(
                            render_source_path, self.settings
                        )
                        source_regions = ()
                        mark_resolution = "cropped"
                        # Those pixels are outside the frame now, so there is
                        # nothing left for our mark to stand in for.
                        source_mark_cover_region = None
                        crop_reason = (
                            "after the repair did not land"
                            if repair_failure is not None
                            else "without needing a repair"
                        )
                        processing_notes.append(
                            f"Framed the source mark out by cropping to "
                            f"{crop[2]}x{crop[3]}, {crop_reason}."
                        )

                if source_regions:
                    # A creator mark was found and no tier removed it. Cutting
                    # the mark's span away or blurring over it are both visible
                    # edits to footage the viewer came for, so the render fails
                    # and lets the next candidate through instead.
                    if removal_grant is None:
                        if self._watermark_cleanup_is_quarantined(
                            brief.source.origin_account
                        ):
                            raise SourceMarkUnrepairable(
                                "detected a source watermark, but automatic cleanup "
                                "is temporarily quarantined for this account and "
                                "repair policy after repeated failures"
                            )
                        raise SourceMarkUnrepairable(
                            "detected a source watermark but no active exact-source "
                            "rights grant explicitly permits watermark removal for "
                            "this route and, when enabled, has current per-account "
                            "canary coverage"
                        )
                    if not inpainting_regions:
                        raise SourceMarkUnrepairable(
                            "detected a source watermark that could not be mapped to "
                            "a repairable source region"
                        )
                    raise SourceMarkUnrepairable(
                        f"{inpainting_backend_label} could not repair the "
                        f"{len(inpainting_regions)} detected source watermark "
                        f"region(s), and it could not be framed out either: "
                        f"{repair_failure}"
                    )
                render_duration_seconds = sum(
                    clip.duration_seconds for clip in render_clips
                )

            phase_timer.begin("upscale")
            # Last link in the source chain, so it composes with the transcode
            # and the inpainting rather than being overwritten by them. A source
            # narrower than the canvas would otherwise be enlarged by the
            # contain fit; lifting it here means the fit only ever downscales.
            upscaler = SourceUpscaleService(settings=self.settings)
            if upscaler.should_rescue(source_media.width):
                # Taken for the rescue as well as the render. This is a ~12
                # minute Real-ESRGAN pass on the same box the renderer runs on,
                # and Remotion's timeout is measured on the Remotion call alone,
                # so an unlocked rescue never overran its own budget - it
                # overran the *other* route's, and the render that died was the
                # one doing no expensive work. Acquired around the rescue only,
                # not the whole source chain, so the cheap steps stay parallel.
                async with self._remotion_lock():
                    outcome = await upscaler.rescue(
                        render_source_path,
                        upscaled_source_path,
                    )
                if outcome.applied and outcome.output_path is not None:
                    render_source_path = outcome.output_path
                    source_media = await probe_media_file(
                        render_source_path,
                        self.settings,
                    )
                    processing_notes.append(
                        "Rescued the undersized source with Real-ESRGAN, "
                        f"{outcome.width}x{outcome.height} from "
                        f"{outcome.frames} frames, so the vertical fit "
                        "downscales it instead of enlarging it."
                    )

            phase_timer.begin("composition")
            draft_props = self._map_brief_to_props(
                brief,
                render_source_path.name,
                source_width=source_media.width,
                source_height=source_media.height,
                clips=render_clips,
                show_channel_branding=self._show_channel_sign_off(destination_platform),
                show_subscribe_cue=self._show_subscribe_cue(destination_platform),
            )
            # Placed on the calmest stretch of the edit rather than frame 0,
            # which is the hook — the one moment nothing should sit on top of.
            # The edge it sits on is measured too, because a fixed corner lands
            # on burned-in captions on some sources and clean footage on others.
            mark_start, mark_anchor = await self._choose_mark_placement(
                render_source_path,
                draft_props["clips"],
                source_height=source_media.height,
            )
            job = {
                "compositionId": self.settings.remotion_composition_id,
                "outputPath": str(output_path),
                "publicDir": str(work_dir),
                "inputProps": self._map_brief_to_props(
                    brief,
                    render_source_path.name,
                    source_width=source_media.width,
                    source_height=source_media.height,
                    clips=render_clips,
                    mark_start_in_frames=mark_start,
                    mark_anchor=mark_anchor,
                    cover=source_mark_cover_region,
                    cover_is_opaque=channel_mark_covers,
                    show_channel_branding=self._show_channel_sign_off(
                        destination_platform
                    ),
                    show_subscribe_cue=self._show_subscribe_cue(destination_platform),
                ),
                "timeoutMs": int(self.settings.remotion_render_timeout_seconds * 1000),
            }
            # Size the first and normally only delivery encode for Telegram.
            # Remotion owns the H.264 encode already; constraining it here avoids
            # encoding the same repaired pixels a third time after render.
            video_bitrate = min(
                self.settings.remotion_video_bitrate_cap_bps,
                self._delivery_video_bitrate(render_duration_seconds),
            )
            bitrate_kbps = math.ceil(video_bitrate / 1_000)
            job["videoBitrate"] = f"{bitrate_kbps}K"
            job["encodingMaxRate"] = f"{bitrate_kbps}K"
            job["encodingBufferSize"] = f"{bitrate_kbps * 2}K"
            job["x264Preset"] = "medium"
            bundle_cache = self.settings.remotion_bundle_cache_dir.expanduser()
            if bundle_cache.is_symlink():
                raise ValueError("Remotion bundle cache cannot be a symlink")
            resolved_bundle_cache = bundle_cache.resolve()
            project_dir = self.settings.remotion_project_dir.resolve()
            if (
                resolved_bundle_cache == project_dir
                or not resolved_bundle_cache.is_relative_to(project_dir)
            ):
                raise ValueError("Remotion bundle cache must be inside the project directory")
            job["bundleCacheDir"] = str(resolved_bundle_cache)
            job["concurrency"] = self.settings.remotion_render_concurrency
            # Written before the render, not after, so a render that dies still
            # leaves behind the clip plan that killed it.
            self.persist_render_job(
                job, self.render_job_path(work_dir, render_id)
            )
            failure_kind = "render"
            phase_timer.begin("render")
            async with self._remotion_lock():
                result = await self._invoke_remotion(job, job_path)
        except Exception as exc:  # noqa: BLE001 - surfaced as a RenderedAsset error
            _discard_watermark_qa_previews(
                watermark_qa_preview_paths,
                beside=output_path,
            )
            if isinstance(exc, SourceMarkUnrepairable):
                failure_kind = "watermark_removal"
            error_message = f"{type(exc).__name__}: {exc}"[:1_000]
            failure_policy = render_failure_policy(
                failure_kind=failure_kind,
                message=error_message,
                source_mark_unrepairable=isinstance(exc, SourceMarkUnrepairable),
            )
            return RenderedAsset(
                provider=RenderProvider.REMOTION,
                render_id=render_id,
                # Bounded to the model cap: a Remotion failure embeds a JS
                # stack, and an oversized message must record a failed render,
                # not crash the run recording it.
                error_message=error_message[:1_000],
                failure_kind=failure_kind,
                failure_code=failure_policy.code,
                processing_notes=processing_notes,
                source_mark_unrepairable=isinstance(exc, SourceMarkUnrepairable),
                source_mark_repair_attempted=source_mark_repair_attempted,
                phase_timings=phase_timer.snapshot(),
            )
        finally:
            self._cleanup(
                source_path,
                inpainted_source_path,
                transcoded_source_path,
                job_path,
            )

        if result.get("status") != "success" or not output_path.exists():
            _discard_watermark_qa_previews(
                watermark_qa_preview_paths,
                beside=output_path,
            )
            error_message = str(
                result.get("message") or "Remotion render did not produce an output file"
            )[:1_000]
            failure_policy = render_failure_policy(
                failure_kind="render",
                message=error_message,
            )
            return RenderedAsset(
                provider=RenderProvider.REMOTION,
                render_id=render_id,
                error_message=error_message[:1_000],
                failure_kind="render",
                failure_code=failure_policy.code,
                processing_notes=processing_notes,
                source_mark_repair_attempted=source_mark_repair_attempted,
                phase_timings=phase_timer.snapshot(),
            )

        phase_timer.begin("delivery_validation")
        try:
            if self.settings.render_audio_normalization_enabled:
                await self._normalize_audio(output_path)
            await self._fit_for_approval_delivery(
                output_path,
                duration_seconds=render_duration_seconds,
            )
            media_info = await validate_rendered_media(output_path, self.settings)
            # This scan must see the exact video bytes handed to Telegram. The
            # delivery-size pass above can re-encode every frame; verifying its
            # input and hashing its output would leave the approval artifact
            # itself outside the watermark invariant.
            processing_notes.extend(
                await self._verify_source_watermark_removed(
                    output_path,
                    brief,
                    duration_seconds=media_info.duration_seconds,
                    destination_platform=destination_platform,
                )
            )
        except Exception as exc:  # noqa: BLE001 - returned as a typed render failure
            output_path.unlink(missing_ok=True)
            _discard_watermark_qa_previews(
                watermark_qa_preview_paths,
                beside=output_path,
            )
            unrepairable = isinstance(exc, SourceMarkUnrepairable)
            # Every class keeps its text: validate_rendered_media alone raises
            # ValueError with eight different meanings (duration, resolution,
            # fps, codec, audio, decodability...), and a class name cannot say
            # which check refused the file. The unrepairable guard drops the
            # prefix too - its message already names the account and seconds.
            detail = (
                f"{exc}"
                if unrepairable
                else (
                    "Rendered media validation failed: "
                    f"{exc.__class__.__name__}: {exc}"
                )
            )
            failure_kind = "watermark_removal" if unrepairable else "output_validation"
            failure_policy = render_failure_policy(
                failure_kind=failure_kind,
                message=detail,
                source_mark_unrepairable=unrepairable,
            )
            return RenderedAsset(
                provider=RenderProvider.REMOTION,
                render_id=render_id,
                error_message=detail[:1_000],
                failure_kind=failure_kind,
                failure_code=failure_policy.code,
                processing_notes=processing_notes,
                source_mark_unrepairable=unrepairable,
                source_mark_repair_attempted=source_mark_repair_attempted,
                phase_timings=phase_timer.snapshot(),
            )

        output_path.chmod(0o600)

        return RenderedAsset(
            provider=RenderProvider.REMOTION,
            render_id=render_id,
            source_mark_resolution=mark_resolution,
            watermark_repair_qa=watermark_repair_qa,
            watermark_qa_preview_paths=watermark_qa_preview_paths,
            source_mark_repair_attempted=source_mark_repair_attempted,
            output_path=str(output_path),
            content_sha256=sha256_file(output_path),
            duration_seconds=round(media_info.duration_seconds, 3),
            width=media_info.width,
            height=media_info.height,
            processing_notes=processing_notes,
            phase_timings=phase_timer.snapshot(),
        )

    async def _verify_source_watermark_removed(
        self,
        output_path: Path,
        brief: CreativeBrief,
        *,
        duration_seconds: float | None = None,
        destination_platform: Platform | None = None,
    ) -> tuple[str, ...]:
        """Confirm no creator mark survived into the rendered short.

        This is a check, not a repair. The mark is painted out of the source
        before rendering, so anything still visible here means the repair did
        not hold, and the only honest response is to fail the render. Cutting
        the mark's span out of the finished short would drop footage the viewer
        came for, and blurring it would leave a visible smear over the frame.
        """

        source_account = brief.source.origin_account.casefold().lstrip("@")
        if not self._should_clean_source_watermark(brief):
            return ()

        resolved_duration = (
            duration_seconds
            if duration_seconds is not None
            else sum(clip.duration_seconds for clip in brief.clips)
        )
        learned = self._watermark_cleanup_intervals(brief)
        detected = await self._detect_watermark_cleanup_regions(
            output_path,
            source_account=source_account,
            duration_seconds=resolved_duration,
        )
        regions = self._extend_detected_regions_with_learned_intervals(
            detected,
            learned,
            duration_seconds=resolved_duration,
        )
        if not regions:
            return ()
        spans = ", ".join(f"{region.start:.2f}-{region.end:.2f}s" for region in regions)
        raise SourceMarkUnrepairable(
            f"@{source_account} watermark still visible in the rendered short at "
            f"{spans} after source repair"
        )

    def _should_clean_source_watermark(self, brief: CreativeBrief) -> bool:
        """Require evidence before applying destructive source-mark cleanup.

        A reviewer who watched this cut and named the seconds is evidence in its
        own right, and stronger than any stored heuristic, so it short-circuits
        the checks below.

        An installed template is the strongest evidence available, so it is
        accepted on its own. The scan then only ever fires on that one creator's
        stored shape, and it returns nothing at all when no template is
        installed - so "scan this account" cannot become "edit this footage".

        A vision verdict cannot stand in for that. The distinction that matters
        here is creator mark versus broadcaster mark: an ATP, WTA, Wimbledon or
        Roland Garros logo, a sponsor board and a tournament scoreboard all
        belong in the footage, and only a reposting creator's own wordmark has
        to come out. The local vision model does not draw that line - measured,
        it reports a foreign watermark for frames carrying nothing but sponsor
        boards - so gating the scan on it skipped correct removals while adding
        no protection the shape match does not already provide.

        Without a template the historical rule still applies, because
        reviewer-confirmed intervals can drive cleanup on their own.
        """

        if self._reviewer_watermark_intervals:
            return True
        source_account = brief.source.origin_account.casefold().lstrip("@")
        if source_account not in self.settings.source_watermark_cleanup_accounts:
            return False
        if feedback_requires_clean_source_substitution(self.settings):
            return False
        if (
            self._watermark_template_paths(source_account)
            or self._watermark_template_paths(
                source_account,
                suffix=_WATERMARK_CONTRAST_SUFFIX,
            )
            or self._watermark_template_paths(
                source_account,
                suffix=_WATERMARK_PERSIST_SUFFIX,
            )
        ):
            return True

        analysis = brief.source.media_analysis
        assessment = analysis.visual_assessment if analysis is not None else None
        if assessment is None:
            return True
        if assessment.foreign_watermark_visible:
            return True
        return bool(load_feedback_watermark_intervals(brief.source, self.settings))

    def _watermark_cleanup_intervals(
        self,
        brief: CreativeBrief,
    ) -> tuple[tuple[float, float], ...]:
        """Return bounded rendered-time intervals for cleanup.

        Reviewer-reported spans win over both the account gate and the stored
        history: they describe the cut in front of the reviewer, not the account
        in general.
        """

        duration_seconds = sum(clip.duration_seconds for clip in brief.clips)
        if self._reviewer_watermark_intervals:
            learned = self._reviewer_watermark_intervals
        else:
            source_account = brief.source.origin_account.casefold().lstrip("@")
            if source_account not in self.settings.source_watermark_cleanup_accounts:
                return ()
            learned = load_feedback_watermark_intervals(brief.source, self.settings)
        bounded: list[tuple[float, float]] = []
        for start, end in learned:
            safe_start = max(0.0, min(start, duration_seconds))
            safe_end = max(0.0, min(end, duration_seconds))
            if safe_end - safe_start >= 0.25:
                bounded.append((safe_start, safe_end))
        return tuple(bounded[:4])

    def _watermark_template_paths(
        self,
        source_account: str,
        *,
        suffix: str = _WATERMARK_TEMPLATE_SUFFIX,
    ) -> tuple[Path, ...]:
        """Return every installed template file for a source account.

        One creator can stamp more than one mark. Measured on the reference
        creator: their YouTube uploads carry a two-line "MADE BY" wordmark with a
        coloured bar, while the same account's TikTok uploads carry a
        single-line variant with a cursor and no bar. Those are different shapes,
        so one stored mask cannot match both and each variant needs its own file.

        The primary file is ``<handle>.wmtemplate.pgm``; additional variants are
        ``<handle>@<variant>.wmtemplate.pgm``. ``@`` is the separator precisely
        because a normalised handle can never contain one, so a variant file can
        never be confused with a different account's primary.

        An empty result is the fail-closed default: with no stored mark there is
        nothing to match, so nothing is detected and no footage is edited.
        """

        handle = normalize_watermark_template_handle(source_account)
        if handle is None:
            return ()
        root = self.settings.source_watermark_template_dir.expanduser()
        if not root.is_dir() or root.is_symlink():
            return ()
        resolved_root = root.resolve()
        found: list[Path] = []
        for candidate in sorted(root.glob(f"*{suffix}")):
            stem = candidate.name[: -len(suffix)]
            file_handle, _, variant = stem.partition("@")
            if file_handle != handle:
                continue
            if variant and not _WATERMARK_TEMPLATE_VARIANT_PATTERN.fullmatch(variant):
                continue
            if candidate.is_symlink() or not candidate.is_file():
                continue
            # A resolved path that escapes the configured root is treated as
            # absent rather than as an error, so a stray link cannot widen the
            # scan.
            if not candidate.resolve().is_relative_to(resolved_root):
                continue
            found.append(candidate)
        return tuple(found)

    def _load_watermark_templates(
        self,
        source_account: str,
        *,
        suffix: str = _WATERMARK_TEMPLATE_SUFFIX,
    ) -> tuple[_WatermarkTemplate, ...]:
        """Load every stored mark for a source account.

        A missing template is silent and safe. A present but unusable template
        raises: that is an installation defect the operator has to see, not a
        licence to fall back on shape-agnostic guessing.
        """

        handle = normalize_watermark_template_handle(source_account)
        paths = self._watermark_template_paths(source_account, suffix=suffix)
        if not paths:
            return ()
        assert handle is not None  # guaranteed by a non-empty path list
        return tuple(
            build_watermark_template(
                handle,
                decode_watermark_template_pgm(path.read_bytes()),
            )
            for path in paths
        )

    async def _detect_watermark_cleanup_regions(
        self,
        output_path: Path,
        *,
        source_account: str,
        duration_seconds: float,
    ) -> tuple[_WatermarkCleanupRegion, ...]:
        """Locate the account's stored mark in an already-rendered vertical MP4."""

        persistent = await self._detect_persistent_watermark_regions(
            output_path,
            source_account=source_account,
            duration_seconds=duration_seconds,
            scan_start=0.0,
            scan_end=duration_seconds,
        )
        templates = self._load_watermark_templates(source_account)
        contrast_templates = self._load_watermark_templates(
            source_account,
            suffix=_WATERMARK_CONTRAST_SUFFIX,
        )
        if not templates and not contrast_templates:
            return persistent

        regions: list[_WatermarkCleanupRegion] = []
        for selected, local_contrast in (
            (templates, False),
            (contrast_templates, True),
        ):
            if not selected:
                continue
            command = [
                self.settings.ffmpeg_bin,
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(output_path),
                "-vf",
                _watermark_mask_filter(
                    fit_vertical=False,
                    whole_frame=True,
                    local_contrast=local_contrast,
                ),
                "-an",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "monob",
                "pipe:1",
            ]
            process = await spawn_process(command)
            stdout, _stderr = await communicate_with_cleanup(
                process,
                timeout_seconds=self.settings.source_analysis_timeout_seconds,
                timeout_message="source-watermark detection timed out",
            )
            if process.returncode != 0:
                raise RuntimeError("source-watermark detection failed")
            regions.extend(
                self._watermark_regions_for_templates(
                    stdout,
                    templates=selected,
                    duration_seconds=duration_seconds,
                )
            )
        return self._merge_watermark_cleanup_regions(
            (*persistent, *regions),
            duration_seconds=duration_seconds,
        )

    @classmethod
    def _watermark_regions_for_templates(
        cls,
        payload: bytes,
        *,
        templates: tuple[_WatermarkTemplate, ...],
        duration_seconds: float,
    ) -> tuple[_WatermarkCleanupRegion, ...]:
        """Match every stored variant against one decoded scan, then merge.

        The scan is decoded once and each variant is matched over it separately,
        so adding a variant costs matching time only - no extra ffmpeg pass. Each
        variant is judged on its own merits at the same threshold, which keeps a
        single variant's behaviour byte-identical to the single-template case.
        """

        regions: list[_WatermarkCleanupRegion] = []
        for template in templates:
            regions.extend(
                cls._watermark_regions_from_mask_bytes(
                    payload,
                    template=template,
                    duration_seconds=duration_seconds,
                )
            )
        if len(templates) == 1:
            return tuple(regions)
        return cls._merge_watermark_cleanup_regions(
            regions,
            duration_seconds=duration_seconds,
        )

    def _clean_window_shift(
        self,
        clips: Sequence[VideoEditClip],
        regions: Sequence[_WatermarkCleanupRegion],
        *,
        brief: CreativeBrief,
        duration_seconds: float,
    ) -> float | None:
        """How far to move the edit so it clears every detected mark.

        Bounded by two things, and both matter. The scanned window, because
        footage nobody looked at is unknown rather than clean and may carry the
        same mark. And the analysis-approved window, because footage outside it
        failed the media and vision gates - a shift onto it would trade a
        repaired mark for a clip that should never have been eligible.
        """

        scan_start, scan_end = self._source_scan_window(
            brief, duration_seconds=duration_seconds
        )
        analysis = brief.source.media_analysis
        approved_start = (
            analysis.recommended_start_time if analysis is not None else 0.0
        )
        approved_end = (
            analysis.recommended_end_time if analysis is not None else duration_seconds
        )
        allowed = (
            max(scan_start, approved_start or 0.0),
            min(scan_end, approved_end or duration_seconds),
        )
        return clean_window_offset(
            clips=[(clip.start_time, clip.end_time) for clip in clips],
            marked=[(region.start, region.end) for region in regions],
            scanned=allowed,
        )

    def _clean_window_trim(
        self,
        clips: Sequence[VideoEditClip],
        regions: Sequence[_WatermarkCleanupRegion],
        *,
        brief: CreativeBrief,
        duration_seconds: float,
    ) -> tuple[float, float] | None:
        """A shorter window on unmarked footage, when no whole-edit shift fits.

        Bounded by exactly what `_clean_window_shift` is bounded by, and for the
        same reasons: only scanned footage is known to be clean, and only
        analysis-approved footage passed the gates that made the clip eligible.
        """

        scan_start, scan_end = self._source_scan_window(
            brief, duration_seconds=duration_seconds
        )
        analysis = brief.source.media_analysis
        approved_start = (
            analysis.recommended_start_time if analysis is not None else 0.0
        )
        approved_end = (
            analysis.recommended_end_time if analysis is not None else duration_seconds
        )
        allowed = (
            max(scan_start, approved_start or 0.0),
            min(scan_end, approved_end or duration_seconds),
        )
        return clean_window_trim(
            clips=[(clip.start_time, clip.end_time) for clip in clips],
            marked=[(region.start, region.end) for region in regions],
            scanned=allowed,
            minimum_seconds=self.settings.source_mark_trim_min_seconds,
        )

    def _affordable_scan_seconds(self) -> float:
        """How much footage the detector may scan end to end, in seconds.

        The configured duration cap says how long a clip may be; the budget
        says how long the operator is willing to wait. Both are bounds on the
        same window and the tighter one decides, so a long source degrades to
        the approved window instead of spending the posting slot on one
        candidate.
        """

        budget = self.settings.source_watermark_detection_budget_seconds
        return min(
            self.settings.source_watermark_max_scan_seconds,
            budget * _WATERMARK_SCAN_REALTIME_FACTOR,
        )

    def _source_scan_window(
        self,
        brief: CreativeBrief,
        *,
        duration_seconds: float,
    ) -> tuple[float, float]:
        """Choose how much of the source to search for the creator's mark.

        The animation can appear anywhere in a clip, so the whole source is
        scanned whenever it fits inside ``source_watermark_max_scan_seconds``.
        That covers every clip these accounts actually post. Only a source
        longer than the budget falls back to the approved window, padded by the
        detector's own lead/tail so an animation straddling an edge still
        produces its full region; footage outside that window cannot reach the
        output anyway.
        """

        if duration_seconds <= self._affordable_scan_seconds():
            return (0.0, max(0.0, duration_seconds))
        return self._approved_scan_window(brief, duration_seconds=duration_seconds)

    def _approved_scan_window(
        self,
        brief: CreativeBrief,
        *,
        duration_seconds: float,
    ) -> tuple[float, float]:
        """The narrowest window that still covers every frame the edit can use.

        Kept separate from the choice of window because it is also the floor a
        scan degrades to when the wide one does not finish: whatever the reason
        a scan cannot afford the whole source, this much of it is not optional.
        """

        analysis = brief.source.media_analysis
        approved_start = (
            analysis.recommended_start_time if analysis is not None else 0.0
        )
        approved_end = (
            analysis.recommended_end_time if analysis is not None else duration_seconds
        )
        window_start = max(
            approved_start,
            min(clip.start_time for clip in brief.clips),
        )
        window_end = max(
            window_start,
            min(
                approved_end,
                duration_seconds - _WATERMARK_SOURCE_END_GUARD_SECONDS,
            ),
        )
        return (
            max(0.0, window_start - _WATERMARK_TAIL_SECONDS),
            min(duration_seconds, window_end + _WATERMARK_LEAD_SECONDS),
        )

    async def _scan_source_watermark_regions(
        self,
        source_path: Path,
        *,
        brief: CreativeBrief,
        source_account: str,
        duration_seconds: float,
    ) -> tuple[tuple[_WatermarkCleanupRegion, ...], str | None]:
        """Detect the creator's mark with a selected-window fast path.

        Footage outside the approved edit window cannot reach the output, so it
        is wasteful to scan it when the selected frames are clean. If a mark is
        found, the scan expands to the affordable wider window before shifting
        or trimming; that preserves the guarantee that those alternatives use
        only footage actually checked by the detector.

        The legacy wide-first mode still narrows on contention. Selected-first
        mode fails if its required selected scan times out, or if a mark is found
        and the wider evidence needed for avoidance cannot be completed.
        """

        wide_window = self._source_scan_window(
            brief,
            duration_seconds=duration_seconds,
        )
        narrowed_window = self._approved_scan_window(
            brief,
            duration_seconds=duration_seconds,
        )
        selected_first = (
            self.settings.source_watermark_selected_window_first
            and narrowed_window != wide_window
        )
        scan_window = narrowed_window if selected_first else wide_window
        scan_start, scan_end = scan_window
        cache = WatermarkScanCache(self.settings)
        template_paths = (
            *self._watermark_template_paths(source_account),
            *self._watermark_template_paths(
                source_account,
                suffix=_WATERMARK_CONTRAST_SUFFIX,
            ),
            *self._watermark_template_paths(
                source_account,
                suffix=_WATERMARK_PERSIST_SUFFIX,
            ),
        )
        key = cache.build_key(
            source_path,
            source_account=source_account,
            scan_window=scan_window,
            fallback_window=wide_window if selected_first else narrowed_window,
            detector_version=_WATERMARK_SCAN_CACHE_VERSION,
            policy_fingerprint=watermark_scan_policy_fingerprint(
                detector_version=_WATERMARK_SCAN_CACHE_VERSION,
                detector_parameters=_watermark_detector_parameters(),
                template_paths=template_paths,
            ),
        )
        cached = self._load_cached_watermark_scan(cache, key)
        if cached is not None:
            return cached

        async with self._remotion_lock():
            cached = self._load_cached_watermark_scan(cache, key)
            if cached is not None:
                return cached
            result = await self._run_source_watermark_scan(
                source_path,
                source_account=source_account,
                duration_seconds=duration_seconds,
                scan_window=scan_window,
                narrowed_window=narrowed_window,
                expanded_window=wide_window if selected_first else None,
            )
            cache.store(key, self._serialize_watermark_scan(*result))
            return result

    async def _run_source_watermark_scan(
        self,
        source_path: Path,
        *,
        source_account: str,
        duration_seconds: float,
        scan_window: tuple[float, float],
        narrowed_window: tuple[float, float],
        expanded_window: tuple[float, float] | None = None,
    ) -> tuple[tuple[_WatermarkCleanupRegion, ...], str | None]:
        scan_start, scan_end = scan_window
        try:
            regions = await self._detect_source_watermark_regions(
                source_path,
                source_account=source_account,
                duration_seconds=duration_seconds,
                scan_start=scan_start,
                scan_end=scan_end,
            )
        except TimeoutError:
            narrowed_start, narrowed_end = narrowed_window
            if (narrowed_end - narrowed_start) >= (scan_end - scan_start):
                raise
            regions = await self._detect_source_watermark_regions(
                source_path,
                source_account=source_account,
                duration_seconds=duration_seconds,
                scan_start=narrowed_start,
                scan_end=narrowed_end,
            )
            return regions, (
                "Source watermark scan overran its budget over "
                f"{scan_end - scan_start:.1f}s of source and was narrowed to the "
                f"{narrowed_end - narrowed_start:.1f}s the edit draws from."
            )
        if regions and expanded_window is not None:
            expanded_start, expanded_end = expanded_window
            expanded_regions = await self._detect_source_watermark_regions(
                source_path,
                source_account=source_account,
                duration_seconds=duration_seconds,
                scan_start=expanded_start,
                scan_end=expanded_end,
            )
            combined = self._merge_watermark_cleanup_regions(
                (*regions, *expanded_regions),
                duration_seconds=duration_seconds,
            )
            return combined, (
                "A source mark was found in the selected footage, so detection "
                f"expanded from {scan_end - scan_start:.1f}s to "
                f"{expanded_end - expanded_start:.1f}s before considering a "
                "clean shift or trim."
            )
        return regions, None

    @staticmethod
    def _serialize_watermark_scan(
        regions: tuple[_WatermarkCleanupRegion, ...],
        note: str | None,
    ) -> dict[str, Any]:
        def encode_rows(rows: tuple[bytes, ...] | None) -> list[str] | None:
            if rows is None:
                return None
            return [base64.b64encode(row).decode("ascii") for row in rows]

        return {
            "note": note,
            "regions": [
                {
                    "start": region.start,
                    "end": region.end,
                    "y_position": region.y_position,
                    "x_position": region.x_position,
                    "width": region.width,
                    "height": region.height,
                    "footprint": encode_rows(region.footprint),
                    "footprint_timeline": (
                        [
                            {
                                "start": span.start,
                                "end": span.end,
                                "rows": encode_rows(span.rows),
                            }
                            for span in region.footprint_timeline
                        ]
                        if region.footprint_timeline is not None
                        else None
                    ),
                }
                for region in regions
            ],
        }

    @staticmethod
    def _deserialize_watermark_scan(
        payload: dict[str, Any],
    ) -> tuple[tuple[_WatermarkCleanupRegion, ...], str | None]:
        def decode_rows(rows: Any) -> tuple[bytes, ...] | None:
            if rows is None:
                return None
            if not isinstance(rows, list):
                raise ValueError("cached watermark rows must be a list")
            return tuple(base64.b64decode(row, validate=True) for row in rows)

        regions = []
        for raw in payload["regions"]:
            timeline = raw.get("footprint_timeline")
            regions.append(
                _WatermarkCleanupRegion(
                    start=float(raw["start"]),
                    end=float(raw["end"]),
                    y_position=int(raw["y_position"]),
                    x_position=int(raw["x_position"]),
                    width=int(raw["width"]),
                    height=int(raw["height"]),
                    footprint=decode_rows(raw.get("footprint")),
                    footprint_timeline=(
                        tuple(
                            FootprintSpan(
                                start=float(span["start"]),
                                end=float(span["end"]),
                                rows=decode_rows(span["rows"]) or (),
                            )
                            for span in timeline
                        )
                        if timeline is not None
                        else None
                    ),
                )
            )
        note = payload.get("note")
        if note is not None and not isinstance(note, str):
            raise ValueError("cached watermark note must be text")
        return tuple(regions), note

    @classmethod
    def _load_cached_watermark_scan(
        cls,
        cache: WatermarkScanCache,
        key: WatermarkScanCacheKey | None,
    ) -> tuple[tuple[_WatermarkCleanupRegion, ...], str | None] | None:
        payload = cache.load(key)
        if payload is None:
            return None
        try:
            return cls._deserialize_watermark_scan(payload)
        except (KeyError, TypeError, ValueError):
            return None

    async def _detect_source_watermark_regions(
        self,
        source_path: Path,
        *,
        source_account: str,
        duration_seconds: float,
        scan_start: float = 0.0,
        scan_end: float | None = None,
    ) -> tuple[_WatermarkCleanupRegion, ...]:
        """Detect source-time mark windows after mirroring the vertical render fit."""

        # No installed template means no detection at all: the scan is skipped
        # before ffmpeg is even launched, so an unconfigured account costs
        # nothing and can never produce a destructive edit.
        window_start = max(0.0, min(scan_start, max(0.0, duration_seconds)))
        window_end = (
            max(0.0, duration_seconds)
            if scan_end is None
            else max(window_start, min(scan_end, max(0.0, duration_seconds)))
        )
        window_duration = window_end - window_start
        persistent = await self._detect_persistent_watermark_regions(
            source_path,
            source_account=source_account,
            duration_seconds=duration_seconds,
            scan_start=window_start,
            scan_end=window_end,
        )
        templates = self._load_watermark_templates(source_account)
        contrast_templates = self._load_watermark_templates(
            source_account,
            suffix=_WATERMARK_CONTRAST_SUFFIX,
        )
        if not templates and not contrast_templates:
            return persistent

        max_frames = math.ceil(window_duration * _WATERMARK_SCAN_FPS) + 1
        regions: list[_WatermarkCleanupRegion] = []
        for selected, local_contrast in (
            (templates, False),
            (contrast_templates, True),
        ):
            if not selected:
                continue
            command = [
                self.settings.ffmpeg_bin,
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                f"{window_start:.3f}",
                "-i",
                str(source_path),
                "-vf",
                _watermark_mask_filter(
                    fit_vertical=True,
                    whole_frame=True,
                    local_contrast=local_contrast,
                ),
                "-an",
                "-frames:v",
                str(max_frames),
                "-f",
                "rawvideo",
                "-pix_fmt",
                "monob",
                "pipe:1",
            ]
            process = await spawn_process(command)
            stdout, _stderr = await communicate_with_cleanup(
                process,
                timeout_seconds=self.settings.source_analysis_timeout_seconds,
                timeout_message="source watermark timing analysis timed out",
            )
            if process.returncode != 0:
                raise RuntimeError("source watermark timing analysis failed")
            if len(stdout) > max_frames * _WATERMARK_MASK_FRAME_BYTES:
                raise RuntimeError(
                    "source watermark timing analysis exceeded its frame bound"
                )
            regions.extend(
                await asyncio.to_thread(
                    self._watermark_regions_for_templates,
                    stdout,
                    templates=selected,
                    duration_seconds=window_duration,
                )
            )
        shifted = (
            tuple(regions)
            if not window_start
            else VideoRenderService._shift_watermark_regions(
                tuple(regions),
                window_start=window_start,
            )
        )
        return self._merge_watermark_cleanup_regions(
            (*persistent, *shifted),
            duration_seconds=duration_seconds,
        )

    async def _detect_persistent_watermark_regions(
        self,
        source_path: Path,
        *,
        source_account: str,
        duration_seconds: float,
        scan_start: float,
        scan_end: float,
    ) -> tuple[_WatermarkCleanupRegion, ...]:
        templates = self._load_watermark_templates(
            source_account,
            suffix=_WATERMARK_PERSIST_SUFFIX,
        )
        if not templates:
            return ()
        window_duration = max(0.0, scan_end - scan_start)
        available = int(window_duration * _WATERMARK_SCAN_FPS)
        radius = min(_WATERMARK_PERSIST_RADIUS_FRAMES, (available - 1) // 2)
        if radius < 1:
            return ()
        max_frames = available - 2 * radius
        command = [
            self.settings.ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            f"{scan_start:.3f}",
            "-i",
            str(source_path),
            "-vf",
            _watermark_mask_filter(
                fit_vertical=True,
                whole_frame=True,
                persist_radius=radius,
            ),
            "-an",
            "-frames:v",
            str(max_frames),
            "-f",
            "rawvideo",
            "-pix_fmt",
            "monob",
            "pipe:1",
        ]
        process = await spawn_process(command)
        stdout, _stderr = await communicate_with_cleanup(
            process,
            timeout_seconds=self.settings.source_analysis_timeout_seconds,
            timeout_message="persistent watermark analysis timed out",
        )
        if process.returncode != 0:
            raise RuntimeError("persistent watermark analysis failed")
        if len(stdout) > max_frames * _WATERMARK_MASK_FRAME_BYTES:
            raise RuntimeError("persistent watermark analysis exceeded its frame bound")
        return await asyncio.to_thread(
            self._persistent_regions_for_templates,
            stdout,
            templates=templates,
            duration_seconds=duration_seconds,
        )

    @staticmethod
    def _persistent_regions_for_templates(
        payload: bytes,
        *,
        templates: Sequence[_WatermarkTemplate],
        duration_seconds: float,
    ) -> tuple[_WatermarkCleanupRegion, ...]:
        if len(payload) % _WATERMARK_MASK_FRAME_BYTES:
            raise RuntimeError("persistent watermark detector returned malformed frames")
        frame_count = len(payload) // _WATERMARK_MASK_FRAME_BYTES
        if not frame_count:
            return ()
        required = max(1, math.ceil(_WATERMARK_PERSIST_MIN_SHARE * frame_count))
        regions: list[_WatermarkCleanupRegion] = []
        for template in templates:
            home_x = max(0, min(template.x, VERTICAL_WIDTH - template.width))
            home_y = max(0, min(template.y, VERTICAL_HEIGHT - template.height))
            hits = 0
            best_at: tuple[int, int] | None = None
            best_score = 0.0
            for index in range(frame_count):
                rows = _watermark_frame_rows(payload, index)
                frame_best = 0.0
                frame_at: tuple[int, int] | None = None
                for delta_y in range(
                    -_WATERMARK_TEMPLATE_SEARCH_RADIUS,
                    _WATERMARK_TEMPLATE_SEARCH_RADIUS + 1,
                ):
                    for delta_x in range(
                        -_WATERMARK_TEMPLATE_SEARCH_RADIUS,
                        _WATERMARK_TEMPLATE_SEARCH_RADIUS + 1,
                    ):
                        score = _watermark_iou_at(
                            rows,
                            template,
                            home_x + delta_x,
                            home_y + delta_y,
                        )
                        if score > frame_best:
                            frame_best = score
                            frame_at = (home_x + delta_x, home_y + delta_y)
                if frame_best >= _WATERMARK_TEMPLATE_MIN_IOU:
                    hits += 1
                    if frame_best > best_score:
                        best_score = frame_best
                        best_at = frame_at
            if hits < required or best_at is None:
                continue
            left = max(0, best_at[0] - _WATERMARK_CLEANUP_SIDE_PADDING)
            top = max(0, best_at[1] - _WATERMARK_CLEANUP_TOP_PADDING)
            right = min(
                VERTICAL_WIDTH,
                best_at[0] + template.width + _WATERMARK_CLEANUP_SIDE_PADDING,
            )
            bottom = min(
                VERTICAL_HEIGHT,
                best_at[1] + template.height + _WATERMARK_CLEANUP_TOP_PADDING,
            )
            footprint = [bytearray(right - left) for _ in range(bottom - top)]
            row_offset = best_at[1] - top
            column_offset = best_at[0] - left
            for row_index, row in enumerate(template.rows):
                footprint[row_offset + row_index][
                    column_offset : column_offset + template.width
                ] = row
            regions.append(
                _WatermarkCleanupRegion(
                    start=0.0,
                    end=max(0.0, duration_seconds),
                    y_position=top,
                    x_position=left,
                    width=right - left,
                    height=bottom - top,
                    footprint=tuple(bytes(row) for row in footprint),
                )
            )
        return tuple(regions)

    def _source_inpainting_grant(
        self,
        brief: CreativeBrief,
        *,
        destination_platform: Platform | None,
    ) -> RightsGrant | None:
        """Require the exact source route to have active derivative-edit rights."""

        if (
            self.settings.video_inpainting_backend
            not in REPAIRING_INPAINTING_BACKENDS
        ):
            return None
        return self._source_watermark_removal_grant(
            brief,
            destination_platform=destination_platform,
        )

    def _source_watermark_removal_grant(
        self,
        brief: CreativeBrief,
        *,
        destination_platform: Platform | None,
    ) -> RightsGrant | None:
        """Require explicit watermark-removal permission for the exact route.

        Cropping, covering, and painting the mark out all remove the source
        creator's identifying credit. Ordinary derivative-edit permission does
        not imply that the agreement permits any of those operations.
        """

        if destination_platform is None or not self.settings.source_rights_confirmed:
            return None
        source_account = brief.source.origin_account.casefold().lstrip("@")
        if (
            source_account not in self.settings.source_watermark_cleanup_accounts
            or source_account not in self.settings.approved_source_accounts
        ):
            return None
        grant = RightsLedger.from_settings(self.settings).active_grant_for(
            source_account=source_account,
            source_platform=brief.source.platform,
            destination_platform=destination_platform,
            destination_territory=self.settings.destination_territory,
            watermark_removal_required=True,
        )
        if grant is None or not watermark_cleanup_canary_ready(
            self.settings,
            source_account,
        ):
            return None
        if self._watermark_cleanup_is_quarantined(source_account):
            return None
        return grant

    def _watermark_cleanup_is_quarantined(self, source_account: str) -> bool:
        normalized = source_account.casefold().lstrip("@")
        return WatermarkQuarantineStore(self.settings).is_quarantined(
            normalized,
            policy_fingerprint=watermark_repair_policy_fingerprint(self.settings),
        )

    def _inpainting_licence_reference(self) -> str:
        """Return the non-secret licence basis recorded with an applied repair."""

        reference = getattr(self._inpainting_adapter, "license_reference", None)
        return reference or "unrecorded"

    @staticmethod
    def _source_inpainting_regions(
        regions: tuple[_WatermarkCleanupRegion, ...],
        *,
        source_width: int,
        source_height: int,
    ) -> tuple[InpaintingRegion, ...]:
        """Map detector coordinates from the 1080x1920 contain fit to source pixels."""

        if source_width <= 0 or source_height <= 0:
            return ()
        scale = min(
            VERTICAL_WIDTH / source_width,
            VERTICAL_HEIGHT / source_height,
        )
        displayed_width = source_width * scale
        displayed_height = source_height * scale
        pad_x = (VERTICAL_WIDTH - displayed_width) / 2
        pad_y = (VERTICAL_HEIGHT - displayed_height) / 2

        mapped: list[InpaintingRegion] = []
        for region in regions:
            x_start = max(
                0,
                math.floor((region.x_position - pad_x) / scale),
            )
            y_start = max(
                0,
                math.floor((region.y_position - pad_y) / scale),
            )
            x_end = min(
                source_width,
                math.ceil(
                    (region.x_position + region.width - pad_x)
                    / scale
                ),
            )
            y_end = min(
                source_height,
                math.ceil(
                    (region.y_position + region.height - pad_y)
                    / scale
                ),
            )
            if x_end <= x_start or y_end <= y_start:
                continue
            footprint = VideoRenderService._resample_footprint(
                region,
                region.footprint,
                x_start=x_start,
                y_start=y_start,
                width=x_end - x_start,
                height=y_end - y_start,
                scale=scale,
                pad_x=pad_x,
                pad_y=pad_y,
            )
            mapped.append(
                InpaintingRegion(
                    start_time=region.start,
                    end_time=region.end,
                    x=x_start,
                    y=y_start,
                    width=x_end - x_start,
                    height=y_end - y_start,
                    footprint=footprint,
                    footprint_timeline=(
                        None
                        if footprint is None
                        else VideoRenderService._resample_footprint_timeline(
                            region,
                            x_start=x_start,
                            y_start=y_start,
                            width=x_end - x_start,
                            height=y_end - y_start,
                            scale=scale,
                            pad_x=pad_x,
                            pad_y=pad_y,
                        )
                    ),
                )
            )
        return tuple(mapped)


    @staticmethod
    def _watermark_regions_from_mask_bytes(
        payload: bytes,
        *,
        template: _WatermarkTemplate,
        duration_seconds: float,
    ) -> tuple[_WatermarkCleanupRegion, ...]:
        """Find one creator's stored mark anywhere in the frame, at any time.

        The scan used to look only inside a fixed crop and only within 5px of
        where the template was captured. Both assumptions are wrong on real
        footage: the same creator places the same wordmark 160px apart between
        uploads, so real marks went undetected.

        Position independence does not weaken the guarantee. Running this exact
        IoU metric at EVERY placement of every frame across the fixture set -
        about 6.4e9 placements on clip/template pairs with no such mark - the
        highest score clean footage reached was 0.406 against the 0.60
        threshold, with zero crossings. Painted court lettering, sponsor boards,
        scoreboards, freeze frames and locked-off shots are all in that set. The
        anchor below is therefore a COST device, not a safety device, and its
        only failure mode is a miss.

        Anchor a placement on any single frame, then judge it over time with the
        unchanged temporal rules.
        """

        if len(payload) % _WATERMARK_MASK_FRAME_BYTES != 0:
            raise RuntimeError("source-watermark detector returned malformed frames")
        if not payload:
            return ()

        frame_count = len(payload) // _WATERMARK_MASK_FRAME_BYTES
        frames = [_watermark_frame_bits(payload, index) for index in range(frame_count)]
        row_cache: dict[int, list[int]] = {}

        def rows_for(index: int) -> list[int]:
            cached = row_cache.get(index)
            if cached is None:
                cached = _watermark_frame_rows(payload, index)
                if len(row_cache) >= 8:
                    row_cache.pop(next(iter(row_cache)))
                row_cache[index] = cached
            return cached

        minimum_blob = max(
            _WATERMARK_ANCHOR_MIN_BLOB_PIXELS,
            int(_WATERMARK_ANCHOR_MIN_BLOB_SHARE * template.population),
        )
        # Where this mark sat when it was captured. A creator stamps the same
        # graphic in the same place upload after upload, so this is the single
        # most likely origin and it costs one small window per frame to try.
        #
        # It is also the only seed some marks ever get. Residue seeding assumes
        # the mark holds still long enough to survive the static AND and still
        # leave a blob no larger than the mark itself; a wordmark that types
        # itself across the frame in half a second fails that from both sides -
        # too little residue at a longer window, and a blob merged far wider
        # than the template at a shorter one, whose origin range then blows the
        # placement budget. Nothing is relaxed here: the home window is scored
        # by the same IoU bar as any other candidate.
        home = (
            max(0, min(template.x, VERTICAL_WIDTH - template.width)),
            max(0, min(template.y, VERTICAL_HEIGHT - template.height)),
        )
        home_window = (
            max(0, home[0] - _WATERMARK_TEMPLATE_SEARCH_RADIUS),
            min(
                VERTICAL_WIDTH - template.width,
                home[0] + _WATERMARK_TEMPLATE_SEARCH_RADIUS,
            ),
            max(0, home[1] - _WATERMARK_TEMPLATE_SEARCH_RADIUS),
            min(
                VERTICAL_HEIGHT - template.height,
                home[1] + _WATERMARK_TEMPLATE_SEARCH_RADIUS,
            ),
        )
        home_cost = (home_window[1] - home_window[0] + 1) * (
            home_window[3] - home_window[2] + 1
        )
        seeds: list[tuple[int, int]] = []
        for index in range(frame_count):
            if len(seeds) >= _WATERMARK_MAX_SEEDS:
                break
            residue = _watermark_anchor_residue(frames, index)
            candidates: list[tuple[int, tuple[int, int, int, int]]] = []
            if home_window[0] <= home_window[1] and home_window[2] <= home_window[3]:
                candidates.append((home_cost, home_window))
            for blob in _watermark_residue_blobs(residue) if residue else ():
                if blob[0] < minimum_blob:
                    continue
                window = _watermark_placement_windows(blob, template)
                if window is None:
                    continue
                xa, xb, ya, yb = window
                cost = (xb - xa + 1) * (yb - ya + 1)
                if cost > _WATERMARK_ANCHOR_BLOB_BUDGET:
                    continue
                candidates.append((cost, window))
            if not candidates:
                continue
            # Cheapest first. A pinned wordmark is a compact blob costing a few
            # hundred placements; a wide thin one implies tens of thousands and,
            # ordered any other way, eats the budget and loses the real mark.
            candidates.sort(key=lambda item: item[0])
            spent = 0
            rows = rows_for(index)
            for cost, (xa, xb, ya, yb) in candidates:
                if spent + cost > _WATERMARK_ANCHOR_FRAME_BUDGET:
                    break
                spent += cost
                # Take the BEST placement in the window, not the first one over
                # the bar. Several neighbouring placements clear the threshold on
                # a real mark, and seeding whichever came first in scan order
                # anchors the repair box a few pixels off the mark.
                best_score = 0.0
                best_at: tuple[int, int] | None = None
                for y in range(ya, yb + 1):
                    for x in range(xa, xb + 1):
                        score = _watermark_iou_at(rows, template, x, y)
                        if score > best_score:
                            best_score = score
                            best_at = (x, y)
                if best_at is None or best_score < _WATERMARK_TEMPLATE_MIN_IOU:
                    continue
                if any(
                    abs(best_at[0] - sx) <= _WATERMARK_SEED_DEDUPE_PIXELS
                    and abs(best_at[1] - sy) <= _WATERMARK_SEED_DEDUPE_PIXELS
                    for sx, sy in seeds
                ):
                    continue
                seeds.append(best_at)
                if len(seeds) >= _WATERMARK_MAX_SEEDS:
                    break

        if not seeds:
            return ()

        regions: list[_WatermarkCleanupRegion] = []
        wobble = range(
            -_WATERMARK_SEED_WOBBLE_PIXELS, _WATERMARK_SEED_WOBBLE_PIXELS + 1
        )
        for seed_x, seed_y in seeds:
            # The box this placement will repair. Presence is measured in
            # exactly that box, because the question growth has to answer is
            # "is any of the mark still inside what we are about to repair",
            # not "does this frame still look like the template".
            box_x = max(0, seed_x - _WATERMARK_CLEANUP_SIDE_PADDING)
            box_y = max(0, seed_y - _WATERMARK_CLEANUP_TOP_PADDING)
            box_right = min(
                VERTICAL_WIDTH,
                seed_x + template.width + _WATERMARK_CLEANUP_SIDE_PADDING,
            )
            box_bottom = min(
                VERTICAL_HEIGHT,
                seed_y + template.height + _WATERMARK_CLEANUP_TOP_PADDING,
            )
            scores: list[float] = []
            presence: list[int] = []
            for index in range(frame_count):
                rows = rows_for(index)
                best = 0.0
                for dy in wobble:
                    for dx in wobble:
                        score = _watermark_iou_at(
                            rows,
                            template,
                            seed_x + dx,
                            seed_y + dy,
                            minimum=_WATERMARK_TEMPLATE_FADE_IOU,
                        )
                        if score > best:
                            best = score
                scores.append(best)
                presence.append(
                    _watermark_box_population(
                        rows,
                        x0=box_x,
                        y0=box_y,
                        x1=box_right,
                        y1=box_bottom,
                    )
                )
            regions.extend(
                VideoRenderService._watermark_regions_from_scores(
                    scores,
                    presence=presence,
                    duration_seconds=duration_seconds,
                    x_position=seed_x,
                    y_position=seed_y,
                    template=template,
                    rows_for=rows_for,
                )
            )
        return VideoRenderService._merge_watermark_cleanup_regions(
            regions,
            duration_seconds=duration_seconds,
        )

    @staticmethod
    def _watermark_regions_from_scores(
        scores: list[float],
        *,
        presence: list[int],
        duration_seconds: float,
        x_position: int,
        y_position: int,
        template: _WatermarkTemplate,
        rows_for: Callable[[int], list[int]] | None = None,
    ) -> list[_WatermarkCleanupRegion]:
        """Apply the temporal rules to one placement's score series.

        ``presence`` is the lit-pixel count inside the repair box for the same
        frames, and only widens a window a full-strength core already justified.
        """

        hits = [
            index
            for index, score in enumerate(scores)
            if score >= _WATERMARK_TEMPLATE_MIN_IOU
        ]
        runs: list[list[int]] = []
        for index in hits:
            if runs and index == runs[-1][-1] + 1:
                runs[-1].append(index)
            else:
                runs.append([index])

        regions: list[_WatermarkCleanupRegion] = []
        fade_limit = int(
            _WATERMARK_TEMPLATE_MAX_FADE_SECONDS * _WATERMARK_SCAN_FPS
        )
        def still_on_screen(index: int) -> bool:
            """Either the shape still partly agrees, or the box is still lit.

            An animated mark's last frames are not a faint version of the
            template, they are a different graphic - a cursor bar sitting where
            the erased text used to be. Those frames score 0.000, so shape
            agreement alone ends the window a second early.
            """

            return (
                scores[index] >= _WATERMARK_TEMPLATE_FADE_IOU
                or presence[index] >= _WATERMARK_TAIL_MIN_PIXELS
            )

        for run in runs:
            if len(run) < _WATERMARK_TEMPLATE_MIN_RUN_FRAMES and not any(
                scores[index] >= _WATERMARK_TEMPLATE_SOLO_IOU for index in run
            ):
                continue
            first, last = run[0], run[-1]
            if (last - first) / _WATERMARK_SCAN_FPS > (
                _WATERMARK_TEMPLATE_MAX_RUN_SECONDS
            ):
                continue
            grown_first = first
            for step in range(1, fade_limit + 1):
                candidate = first - step
                if candidate < 0 or not still_on_screen(candidate):
                    break
                grown_first = candidate
            grown_last = last
            for step in range(1, fade_limit + 1):
                candidate = last + step
                if candidate >= len(scores) or not still_on_screen(candidate):
                    break
                grown_last = candidate
            start = max(
                0.0,
                grown_first / _WATERMARK_SCAN_FPS
                - _WATERMARK_TEMPLATE_BOUNDARY_PAD_SECONDS,
            )
            end = min(
                duration_seconds,
                grown_last / _WATERMARK_SCAN_FPS
                + _WATERMARK_TEMPLATE_BOUNDARY_PAD_SECONDS,
            )
            if end - start < 0.25:
                continue
            box_x = max(0, x_position - _WATERMARK_CLEANUP_SIDE_PADDING)
            box_y = max(0, y_position - _WATERMARK_CLEANUP_TOP_PADDING)
            box_width = min(
                VERTICAL_WIDTH,
                template.width + 2 * _WATERMARK_CLEANUP_SIDE_PADDING,
            )
            box_height = min(
                VERTICAL_HEIGHT,
                template.height + 2 * _WATERMARK_CLEANUP_TOP_PADDING,
            )
            footprint, timeline = _watermark_glyph_footprint(
                template,
                seed_x=x_position,
                seed_y=y_position,
                box_x=box_x,
                box_y=box_y,
                box_width=box_width,
                box_height=box_height,
                rows_for=rows_for,
                first_index=grown_first,
                last_index=grown_last,
                scores=scores,
                start=start,
                end=end,
                frame_count=len(scores),
            )
            regions.append(
                _WatermarkCleanupRegion(
                    start=start,
                    end=end,
                    y_position=box_y,
                    x_position=box_x,
                    width=box_width,
                    height=box_height,
                    footprint=footprint,
                    footprint_timeline=timeline,
                )
            )
        return regions

    @staticmethod
    def _merge_watermark_cleanup_regions(
        regions: tuple[_WatermarkCleanupRegion, ...]
        | list[_WatermarkCleanupRegion],
        *,
        duration_seconds: float,
    ) -> tuple[_WatermarkCleanupRegion, ...]:
        """Clamp and merge overlapping detections at the same vertical position."""

        bounded = sorted(
            (
                VideoRenderService._retimed_region(
                    region,
                    start=max(0.0, min(region.start, duration_seconds)),
                    end=max(0.0, min(region.end, duration_seconds)),
                )
                for region in regions
                if region.end - region.start >= 0.25
            ),
            key=lambda region: (region.start, region.y_position),
        )
        merged: list[_WatermarkCleanupRegion] = []
        for region in bounded:
            if region.end <= region.start:
                continue
            if (
                merged
                and region.start <= merged[-1].end + 0.5
                and abs(region.y_position - merged[-1].y_position) <= 50
            ):
                previous = merged[-1]
                # Merging two placements has to cover BOTH boxes, or the
                # union window repairs less than the detections asked for.
                left = min(previous.x_position, region.x_position)
                top = min(previous.y_position, region.y_position)
                right = max(
                    previous.x_position + previous.width,
                    region.x_position + region.width,
                )
                bottom = max(
                    previous.y_position + previous.height,
                    region.y_position + region.height,
                )
                merged[-1] = _WatermarkCleanupRegion(
                    start=previous.start,
                    end=max(previous.end, region.end),
                    y_position=top,
                    x_position=left,
                    width=right - left,
                    height=bottom - top,
                    # Two placements merged into one box: their shapes no longer
                    # describe it, and a wrong shape would leave part of a mark
                    # unrepaired. Repairing the whole union box is the safe
                    # reading of "we found the mark in both of these".
                    footprint=_merge_watermark_footprints(
                        previous,
                        region,
                        left=left,
                        top=top,
                        width=right - left,
                        height=bottom - top,
                    ),
                    footprint_timeline=_merge_watermark_footprint_timelines(
                        previous,
                        region,
                        left=left,
                        top=top,
                        width=right - left,
                        height=bottom - top,
                        start=previous.start,
                        end=max(previous.end, region.end),
                    ),
                )
            else:
                merged.append(region)
        return tuple(merged[:8])

    @staticmethod
    def _retimed_region(
        region: _WatermarkCleanupRegion,
        *,
        start: float,
        end: float,
    ) -> _WatermarkCleanupRegion:
        """Move a region's window, re-tiling its footprint timeline onto it."""

        return replace(
            region,
            start=start,
            end=end,
            footprint_timeline=_clip_footprint_timeline(
                region.footprint_timeline,
                start=start,
                end=end,
            ),
        )

    @staticmethod
    def _resample_footprint(
        region: _WatermarkCleanupRegion,
        source: tuple[bytes, ...] | None,
        *,
        x_start: int,
        y_start: int,
        width: int,
        height: int,
        scale: float,
        pad_x: float,
        pad_y: float,
    ) -> tuple[bytes, ...] | None:
        """Carry a fit-space shape into source pixels by nearest neighbour.

        Detection works on the normalised vertical fit; the repair works on the
        source's own pixels. Anything that cannot be mapped cleanly returns
        None, which repairs the whole rectangle exactly as before.
        """

        if source is None or width <= 0 or height <= 0 or scale <= 0:
            return None
        rows: list[bytearray] = []
        for source_y in range(y_start, y_start + height):
            fit_row = int((source_y + 0.5) * scale + pad_y) - region.y_position
            row = bytearray(width)
            if 0 <= fit_row < region.height:
                source_row = source[fit_row]
                for index, source_x in enumerate(range(x_start, x_start + width)):
                    fit_col = int((source_x + 0.5) * scale + pad_x) - region.x_position
                    if 0 <= fit_col < region.width and source_row[fit_col]:
                        row[index] = 1
            rows.append(row)
        if not any(any(row) for row in rows):
            return None
        return tuple(bytes(row) for row in rows)

    @staticmethod
    def _resample_footprint_timeline(
        region: _WatermarkCleanupRegion,
        *,
        x_start: int,
        y_start: int,
        width: int,
        height: int,
        scale: float,
        pad_x: float,
        pad_y: float,
    ) -> tuple[FootprintSpan, ...] | None:
        """Carry each slice of a timeline into source pixels.

        A slice that resamples to nothing keeps its place with an empty shape
        rather than being dropped: it says the mark is not on screen then, and
        the timeline has to stay gapless for that to be an instruction rather
        than a hole.
        """

        if region.footprint_timeline is None:
            return None
        spans = tuple(
            replace(
                span,
                rows=VideoRenderService._resample_footprint(
                    region,
                    span.rows,
                    x_start=x_start,
                    y_start=y_start,
                    width=width,
                    height=height,
                    scale=scale,
                    pad_x=pad_x,
                    pad_y=pad_y,
                )
                or tuple(bytes(width) for _ in range(height)),
            )
            for span in region.footprint_timeline
        )
        if not any(any(any(row) for row in span.rows) for span in spans):
            return None
        return spans

    @staticmethod
    def _shift_watermark_regions(
        regions: tuple[_WatermarkCleanupRegion, ...],
        *,
        window_start: float,
    ) -> tuple[_WatermarkCleanupRegion, ...]:
        """Move regions back to source time, carrying their detected geometry.

        The scan reports window-relative timing, so a narrowed scan has to add
        its offset back. Only the timing moves: a region's box is where the
        mark actually matched, and rebuilding without it silently reinstates
        the dataclass defaults - the legacy fixed crop - which would repair a
        box unrelated to the mark. The footprint timeline is timing too, so it
        moves with the window or its slices would describe the wrong moments.
        """

        return tuple(
            replace(
                region,
                start=region.start + window_start,
                end=region.end + window_start,
                footprint_timeline=(
                    None
                    if region.footprint_timeline is None
                    else tuple(
                        replace(
                            span,
                            start=span.start + window_start,
                            end=span.end + window_start,
                        )
                        for span in region.footprint_timeline
                    )
                ),
            )
            for region in regions
        )

    @staticmethod
    def _extend_detected_regions_with_learned_intervals(
        regions: tuple[_WatermarkCleanupRegion, ...],
        learned: tuple[tuple[float, float], ...],
        *,
        duration_seconds: float,
    ) -> tuple[_WatermarkCleanupRegion, ...]:
        """Use learned timing only when a visual detection supplies safe geometry."""

        extended: list[_WatermarkCleanupRegion] = []
        for region in regions:
            start = region.start
            end = region.end
            for learned_start, learned_end in learned:
                if learned_start <= end + 0.5 and learned_end >= start - 0.5:
                    start = min(start, learned_start)
                    end = max(end, learned_end)
            extended.append(
                VideoRenderService._retimed_region(
                    region,
                    start=max(0.0, start),
                    end=min(duration_seconds, end),
                )
            )
        return VideoRenderService._merge_watermark_cleanup_regions(
            extended,
            duration_seconds=duration_seconds,
        )


    async def _frame_out_source_mark(
        self,
        source_path: Path,
        destination: Path,
        regions: Sequence[_WatermarkCleanupRegion],
        *,
        source_width: int,
        source_height: int,
    ) -> tuple[int, int, int, int] | None:
        """Put every detected mark outside the frame, or None if unaffordable.

        A method rather than a branch inside the source chain so it can be run
        against a real file: the claim worth testing is that the detector finds
        nothing in the result, and no test of the rectangle alone can make it.
        """

        crop = self._crop_clearing_source_marks(
            regions, source_width=source_width, source_height=source_height
        )
        if crop is None:
            return None
        await self._crop_source_clear_of_marks(source_path, destination, crop)
        return crop

    def _crop_clearing_source_marks(
        self,
        regions: Sequence[_WatermarkCleanupRegion],
        *,
        source_width: int,
        source_height: int,
    ) -> tuple[int, int, int, int] | None:
        """Where to crop, in the source's own pixels.

        Detection reports in the normalised 1080x1920 fit and the crop is
        applied to the source, which are only the same thing for a source that
        is already 9:16. Mixing them is silent and it does not fail safe: a
        1080x1540 source pads 190px, so fit coordinates make a 209px bottom
        margin look like 19px, and the crop that comes back leaves the mark on
        screen. The repair's own mapping is reused so the two cannot drift.
        """

        mapped = VideoRenderService._source_inpainting_regions(
            regions, source_width=source_width, source_height=source_height
        )
        if not mapped:
            return None
        return frame_crop_clearing(
            tuple(
                _WatermarkCleanupRegion(
                    start=region.start_time,
                    end=region.end_time,
                    x_position=region.x,
                    y_position=region.y,
                    width=region.width,
                    height=region.height,
                )
                for region in mapped
            ),
            source_width=source_width,
            source_height=source_height,
            max_share=effective_source_mark_crop_share(self.settings),
        )

    async def _refine_region_footprints(
        self,
        source_path: Path,
        regions: Sequence[InpaintingRegion],
    ) -> tuple[InpaintingRegion, ...]:
        """Re-measure each region's shape at the source's own frame rate.

        Detection runs at 4fps over whole frames, which is the right trade for
        finding a mark and the wrong one for following a wipe bar across the
        band. This second pass decodes only the box already located, at full
        rate, so every rendered frame gets the shape that frame actually had.

        A region that cannot be re-measured keeps the timeline detection gave
        it: a failed probe must never widen what gets repaired.
        """

        refined: list[InpaintingRegion] = []
        for region in regions:
            payload = await self._stream_region_mask(source_path, region)
            spans = frame_masks_to_spans(
                payload,
                width=region.width,
                height=region.height,
                start=region.start_time,
                end=region.end_time,
            )
            bound = region.footprint
            if not spans or bound is None:
                refined.append(region)
                continue
            # Union with the stored shape, not intersection. Intersecting was
            # right while the fill invented pixels - masking more meant damaging
            # more, and unbounded measured 23% more painted than the scan-rate
            # footprint. It also dropped the wipe bar, which sweeps outside the
            # stored shape and so survived every repair. With a clean plate the
            # fill is real footage aligned per frame, so covering the bar costs
            # nothing and leaving it uncovered is the most visible artefact on
            # screen.
            combined = tuple(
                replace(
                    span,
                    rows=tuple(
                        bytes(
                            value | bound[index][column]
                            for column, value in enumerate(row)
                        )
                        for index, row in enumerate(span.rows)
                    ),
                )
                for span in spans
            )
            if not any(any(any(row) for row in span.rows) for span in combined):
                refined.append(region)
                continue
            # The union has to admit whatever the frames lit, or it understates
            # what is repaired and the fallback shape is smaller than the spans.
            grown = [bytearray(row) for row in bound]
            for span in combined:
                for index, row in enumerate(span.rows):
                    for column, value in enumerate(row):
                        if value:
                            grown[index][column] = 1
            refined.append(
                replace(
                    region,
                    footprint=tuple(bytes(row) for row in grown),
                    footprint_timeline=combined,
                )
            )
        return tuple(refined)

    async def _stream_region_mask(
        self,
        source_path: Path,
        region: InpaintingRegion,
    ) -> bytes:
        """One thresholded byte per pixel of a region's box, every frame."""

        command = [
            self.settings.ffmpeg_bin,
            "-hide_banner", "-loglevel", "error",
            "-ss", f"{region.start_time:.3f}",
            "-t", f"{region.end_time - region.start_time:.3f}",
            "-i", str(source_path),
            "-vf",
            f"crop={region.width}:{region.height}:{region.x}:{region.y},"
            f"format=gray,geq=lum='gt(lum(X,Y),{_WATERMARK_MASK_LUMA_MIN})*255'",
            "-an", "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1",
        ]
        process = await spawn_process(command)
        stdout, _stderr = await communicate_with_cleanup(
            process,
            timeout_seconds=self.settings.source_analysis_timeout_seconds,
            timeout_message="per-frame watermark refinement timed out",
        )
        return stdout if process.returncode == 0 else b""

    async def _crop_source_clear_of_marks(
        self,
        source_path: Path,
        destination: Path,
        crop: tuple[int, int, int, int],
    ) -> None:
        """Re-encode the source with the marked strip outside the frame."""

        x, y, width, height = crop
        destination.unlink(missing_ok=True)
        command = [
            self.settings.ffmpeg_bin,
            "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(source_path),
            "-vf", f"crop={width}:{height}:{x}:{y}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
            "-pix_fmt", "yuv420p", "-c:a", "copy",
            str(destination),
        ]
        process = await spawn_process(command)
        _stdout, stderr = await communicate_with_cleanup(
            process,
            timeout_seconds=self.settings.source_analysis_timeout_seconds,
            timeout_message="cropping the source clear of its mark timed out",
        )
        if process.returncode != 0:
            raise RuntimeError(
                "could not crop the source clear of its mark: "
                + stderr.decode("utf-8", errors="replace").strip()[-300:]
            )

    async def _transcode_source_for_renderer(
        self,
        source_path: Path,
        destination: Path,
        *,
        source_codec: str,
    ) -> None:
        """Re-encode a source the renderer cannot decode reliably into H.264.

        Chromium decodes HEVC and AV1 only when the host provides a decoder, and
        it fails by repeating the last decoded frame instead of erroring. That
        produced a published-quality render with a 12-second frozen stretch in
        the middle of otherwise clean footage, which no amount of downstream
        validation would have caught: the file is valid, it just stopped moving.
        """

        destination.unlink(missing_ok=True)
        command = [
            self.settings.ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(source_path),
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            # Keep the timeline identical: the clip plan was built against the
            # source's own timestamps, so re-timing here would move every cut.
            "-vsync",
            "cfr",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-movflags",
            "+faststart",
            str(destination),
        ]
        process = await spawn_process(command)
        await communicate_with_cleanup(
            process,
            timeout_seconds=self.settings.remotion_render_timeout_seconds,
            timeout_message=f"{source_codec} source transcode timed out",
        )
        if process.returncode != 0 or not destination.is_file():
            raise RuntimeError(
                f"could not re-encode the {source_codec} source for the renderer"
            )
        destination.chmod(0o600)

    async def _normalize_audio(self, output_path: Path) -> None:
        """Normalize the rendered audio track without re-encoding video frames."""

        normalized_path = output_path.with_name(f"{output_path.stem}.normalized.mp4")
        normalized_path.unlink(missing_ok=True)
        loudness_filter = (
            f"loudnorm=I={self.settings.render_audio_target_lufs:g}:"
            f"TP={self.settings.render_audio_true_peak_db:g}:"
            f"LRA={self.settings.render_audio_loudness_range:g}"
        )
        command = [
            self.settings.ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(output_path),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-af",
            loudness_filter,
            "-movflags",
            "+faststart",
            str(normalized_path),
        ]
        try:
            process = await spawn_process(command)
            _stdout, _stderr = await communicate_with_cleanup(
                process,
                timeout_seconds=self.settings.source_analysis_timeout_seconds,
                timeout_message="rendered-audio normalization timed out",
            )
            if process.returncode != 0 or not normalized_path.is_file():
                raise RuntimeError("rendered-audio normalization failed")
            os.replace(normalized_path, output_path)
            output_path.chmod(0o600)
        finally:
            normalized_path.unlink(missing_ok=True)

    def _delivery_video_bitrate(self, duration_seconds: float) -> int:
        """Return the video bitrate that keeps a muxed review file deliverable."""

        target_total_bps = int(
            self.settings.telegram_max_video_bytes
            * 8
            * 0.88
            / max(duration_seconds, 1.0)
        )
        return max(500_000, target_total_bps - 256_000)

    async def _fit_for_approval_delivery(
        self,
        output_path: Path,
        *,
        duration_seconds: float,
    ) -> None:
        """Keep review videos below Telegram's hard upload boundary."""

        maximum_bytes = self.settings.telegram_max_video_bytes
        if output_path.stat().st_size <= maximum_bytes:
            return
        delivery_path = output_path.with_name(f"{output_path.stem}.delivery.mp4")
        delivery_path.unlink(missing_ok=True)
        video_bitrate = self._delivery_video_bitrate(duration_seconds)
        command = [
            self.settings.ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(output_path),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-b:v",
            str(video_bitrate),
            "-maxrate",
            str(video_bitrate),
            "-bufsize",
            str(video_bitrate * 2),
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "copy",
            "-movflags",
            "+faststart",
            str(delivery_path),
        ]
        try:
            process = await spawn_process(command)
            _stdout, _stderr = await communicate_with_cleanup(
                process,
                timeout_seconds=self.settings.remotion_render_timeout_seconds,
                timeout_message="review-video delivery transcode timed out",
            )
            if process.returncode != 0 or not delivery_path.is_file():
                raise RuntimeError("review-video delivery transcode failed")
            if delivery_path.stat().st_size > maximum_bytes:
                raise RuntimeError("review video exceeds the delivery-size limit")
            os.replace(delivery_path, output_path)
            output_path.chmod(0o600)
        finally:
            delivery_path.unlink(missing_ok=True)

    def _validate_brief_for_render(self, brief: CreativeBrief) -> None:
        """Re-check render-critical timing constraints before dispatch."""

        total_duration = sum(clip.duration_seconds for clip in brief.clips)
        if total_duration < MIN_TARGET_RENDER_SECONDS:
            raise ValueError(
                f"render duration must be at least {MIN_TARGET_RENDER_SECONDS} seconds"
            )
        if total_duration > MAX_TARGET_RENDER_SECONDS:
            raise ValueError(
                f"render duration must not exceed {MAX_TARGET_RENDER_SECONDS} seconds"
            )

        for clip in brief.clips:
            if clip.duration_seconds < 0.75:
                raise ValueError("render clips must be at least 0.75 seconds long")
            if (
                brief.source.duration_seconds is not None
                and clip.end_time
                > brief.source.duration_seconds + SOURCE_END_TOLERANCE_SECONDS
            ):
                raise ValueError("render clip exceeds the known source duration")
            analysis = brief.source.media_analysis
            if analysis is not None and (
                clip.start_time
                < analysis.recommended_start_time - SOURCE_END_TOLERANCE_SECONDS
                or clip.end_time
                > analysis.recommended_end_time + SOURCE_END_TOLERANCE_SECONDS
            ):
                raise ValueError("render clip exceeds the approved media-analysis window")

    def _show_subscribe_cue(self, destination_platform: Platform) -> bool:
        """Whether this render may carry the SUBSCRIBE pill.

        TikTok never does; YouTube only when the operator turned it on.
        """

        return (
            destination_platform != Platform.TIKTOK
            and self.settings.youtube_subscribe_cue_enabled
        )

    def _show_channel_sign_off(self, destination_platform: Platform) -> bool:
        """Whether this render may carry the animated channel sign-off.

        TikTok never does (its guidelines prohibit superimposed brand marks).
        YouTube does only when the operator has turned it on, because the
        sign-off asset this fork inherited names the tennis channel.
        """

        return (
            destination_platform != Platform.TIKTOK
            and self.settings.youtube_channel_sign_off_enabled
        )

    def _map_brief_to_props(
        self,
        brief: CreativeBrief,
        source_basename: str,
        *,
        source_width: int | None = None,
        source_height: int | None = None,
        clips: tuple[VideoEditClip, ...] | None = None,
        mark_start_in_frames: int = 0,
        mark_anchor: str = "bottom",
        cover: "_SourceMarkCover | None" = None,
        cover_is_opaque: bool = False,
        show_channel_branding: bool = True,
        show_subscribe_cue: bool | None = None,
    ) -> dict[str, Any]:
        """Translate a CreativeBrief into AlcarazEdit composition input props."""

        if show_subscribe_cue is None:
            show_subscribe_cue = show_channel_branding

        resolved_clips = clips or tuple(brief.clips)
        clean_footage = feedback_prefers_clean_footage(self.settings)
        burn_hook_text = self.settings.render_burn_hook_text and not clean_footage
        editorial_edit = any(
            clip.role == VideoEditRole.REPLAY for clip in resolved_clips
        )
        return {
            "sourceSrc": source_basename,
            "sourceWidth": source_width,
            "sourceHeight": source_height,
            "hookText": brief.hook_text if burn_hook_text else "",
            # Context on a replay is deliberate - it says what is being replayed
            # - so it is NOT gated on render_burn_hook_text, which switches a
            # different feature that happens to reuse the same string.
            #
            # It is gated on clean_footage. AlcarazEdit resolves openingText as
            # `contextText || hookText`, so an ungated contextText burned text
            # into every replay edit even after a reviewer had explicitly asked
            # for none. A lock a code path can walk around is not a lock.
            "contextText": brief.hook_text if editorial_edit and not clean_footage else "",
            "analysisText": (
                brief.analysis_text
                if brief.format_variant == "analysis" and not clean_footage
                else ""
            ),
            "muteSource": False,
            # TikTok's Content Sharing Guidelines prohibit superimposed brand
            # marks on uploaded content. The same composition remains branded
            # for YouTube, while TikTok omits both the sign-off and subscribe cue.
            "showChannelBranding": show_channel_branding,
            # The subscribe pill carries only the configured handle, so it can
            # stay while the sign-off is off; see youtube_channel_sign_off_enabled
            # and youtube_channel_handle. TikTok still gets neither.
            "showSubscribeCue": show_subscribe_cue,
            "channelHandle": self.settings.youtube_channel_handle,
            "markStartInFrames": mark_start_in_frames,
            "markAnchor": mark_anchor,
            # Where the source's own mark was, so ours can take its place
            # instead of the letterbox bar. ``opaque`` asks for a plate beneath
            # it, which is what makes an imperfect repair shippable rather than
            # fatal. None means nothing was removed and the mark sits where it
            # always has.
            "channelMarkCover": (
                {
                    "x": cover.x,
                    "y": cover.y,
                    "width": cover.width,
                    "height": cover.height,
                    "startInSeconds": cover.start,
                    "endInSeconds": cover.end,
                    "opaque": cover_is_opaque,
                }
                if cover is not None
                else None
            ),
            "clips": [
                {
                    "startInSeconds": clip.start_time,
                    "endInSeconds": clip.end_time,
                    "overlayText": None if clean_footage else clip.overlay_text,
                    "role": clip.role.value,
                    "playbackRate": clip.playback_rate,
                }
                for clip in resolved_clips
            ],
        }

    def _write_mock_output(self, output_path: Path) -> None:
        """Populate a mock render with a small real placeholder video.

        A real file lets the approval and publishing paths run end-to-end during
        the canary rungs where only some services are live (e.g. real Telegram
        review over mocked rendering).
        """

        fixture = self.settings.remotion_project_dir / "fixtures" / "mock_render.mp4"
        if fixture.exists():
            shutil.copyfile(fixture, output_path)
        else:
            output_path.write_bytes(b"\x00")
        output_path.chmod(0o600)

    async def _scan_source_motion(self, source_path: Path) -> list[float]:
        """Sample how much the source is moving, a few times a second.

        Consecutive frames are differenced and averaged, so a locked-off wide
        shot scores near zero while a whip-pan or a cut scores high. Sampling
        beats decoding every frame: the tag sits still for seconds, so the
        resolution that matters is "is this stretch calm", not per-frame detail.

        Best effort. A failure here means the tag falls back to appearing as
        early as it can, which is worse placement but still a finished video —
        not a reason to lose the render.
        """

        command = [
            self.settings.ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "info",
            "-i",
            str(source_path),
            "-vf",
            (
                f"fps={_MOTION_SAMPLE_RATE},scale=160:-1,"
                "tblend=all_mode=difference,signalstats,metadata=print"
            ),
            "-an",
            "-f",
            "null",
            "-",
        ]
        try:
            process = await spawn_process(command)
            _stdout, stderr = await communicate_with_cleanup(
                process,
                timeout_seconds=self.settings.source_analysis_timeout_seconds,
                timeout_message="source motion analysis timed out",
            )
            if process.returncode != 0:
                return []
        except Exception:  # noqa: BLE001 - placement is optional, the render is not
            return []
        return [
            float(match)
            for match in _MOTION_YAVG_PATTERN.findall(stderr.decode("utf-8", "replace"))
        ]

    async def _scan_band_detail(
        self,
        source_path: Path,
        *,
        start_seconds: float,
        duration_seconds: float,
        band: str,
    ) -> float:
        """Average edge energy in one horizontal band of the source.

        Sobel rather than frame differencing, because the things worth avoiding
        are mostly still: burned-in captions, scorebugs, broadcaster bugs. They
        register nothing as motion and a great deal as edges.
        """

        command = [
            self.settings.ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "info",
            "-ss",
            f"{max(0.0, start_seconds):.3f}",
            "-t",
            f"{max(0.1, duration_seconds):.3f}",
            "-i",
            str(source_path),
            "-vf",
            f"fps=2,crop={band},sobel,signalstats,metadata=print",
            "-an",
            "-f",
            "null",
            "-",
        ]
        try:
            process = await spawn_process(command)
            _stdout, stderr = await communicate_with_cleanup(
                process,
                timeout_seconds=self.settings.source_analysis_timeout_seconds,
                timeout_message="source band analysis timed out",
            )
            if process.returncode != 0:
                return 0.0
        except Exception:  # noqa: BLE001 - placement is optional, the render is not
            return 0.0
        values = [
            float(match)
            for match in _MOTION_YAVG_PATTERN.findall(stderr.decode("utf-8", "replace"))
        ]
        return sum(values) / len(values) if values else 0.0

    async def _choose_mark_placement(
        self,
        source_path: Path,
        props_clips: Sequence[Mapping[str, Any]],
        *,
        source_height: int | None,
    ) -> tuple[int, str]:
        """When the sign-off tag appears, and which edge it sits on."""

        window = round(_CHANNEL_MARK_SECONDS * _RENDER_FPS)
        motion = await self._scan_source_motion(source_path)
        if not motion:
            return 0, "bottom"
        series = output_motion_series(
            motion,
            source_sample_rate=_MOTION_SAMPLE_RATE,
            clips=props_clips,
            fps=_RENDER_FPS,
        )
        start_frame = quietest_window_start(series, window)

        # Map the chosen output window back onto the source, so the bands are
        # measured on the footage that will actually be behind the tag.
        times = output_source_times(props_clips, _RENDER_FPS)
        if not times or not source_height:
            return start_frame, "bottom"
        start_seconds = times[min(start_frame, len(times) - 1)]
        end_seconds = times[min(start_frame + window - 1, len(times) - 1)]
        band_height = max(2, int(source_height * _MARK_BAND_FRACTION))
        top_energy, bottom_energy = await asyncio.gather(
            self._scan_band_detail(
                source_path,
                start_seconds=start_seconds,
                duration_seconds=max(0.1, end_seconds - start_seconds),
                band=f"iw:{band_height}:0:0",
            ),
            self._scan_band_detail(
                source_path,
                start_seconds=start_seconds,
                duration_seconds=max(0.1, end_seconds - start_seconds),
                band=f"iw:{band_height}:0:{max(0, source_height - band_height)}",
            ),
        )
        return start_frame, choose_mark_anchor(
            top_energy=top_energy, bottom_energy=bottom_energy
        )

    @staticmethod
    def render_job_path(work_dir: Path, render_id: str) -> Path:
        """Where the durable copy of a render's job file lives.

        Beside the output and named off the same render id, so ``abc123.mp4``
        and ``abc123.job.json`` sort together and neither is ambiguous about
        which render it belongs to.
        """

        return work_dir / f"{render_id}.job.json"

    @staticmethod
    def persist_render_job(job: dict[str, Any], path: Path) -> None:
        """Keep the job that produced a render, for diagnosing it later.

        The transient ``job.json`` is deleted with the downloaded source, which
        leaves a bad render with no record of the clip ranges, playback rates
        and roles that built it. This copy survives, and is written 0600 to
        match the work directory it sits in.

        Failure here is swallowed: the render has already succeeded by this
        point, and losing diagnostics is not a reason to fail a finished video.
        """

        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(job, indent=2, sort_keys=True))
            os.chmod(path, 0o600)
        except OSError:
            pass

    async def _invoke_remotion(
        self,
        job: dict[str, Any],
        job_path: Path,
    ) -> dict[str, Any]:
        """Run the Remotion render bridge as a subprocess and parse its result."""

        fd = os.open(job_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(job))
        os.chmod(job_path, 0o600)
        project_dir = self.settings.remotion_project_dir.resolve()
        script = project_dir / "scripts" / "renderEdit.mjs"
        if not script.exists():
            raise FileNotFoundError(f"Remotion render script not found: {script}")

        process = await spawn_process(
            [self.settings.remotion_node_bin, str(script), str(job_path)],
            runtime="node",
            cwd=str(project_dir),
        )
        stdout, stderr = await communicate_with_cleanup(
            process,
            timeout_seconds=self.settings.remotion_render_timeout_seconds + 30,
            timeout_message="Remotion render timed out",
        )

        parsed = self._parse_render_result(stdout)
        if parsed is not None:
            return parsed
        if process.returncode != 0:
            tail = stderr.decode("utf-8", errors="replace").strip()[-500:]
            return {"status": "error", "message": tail or "Remotion render failed"}
        return {"status": "error", "message": "Remotion render returned no result"}

    @asynccontextmanager
    async def _remotion_lock(self) -> AsyncIterator[None]:
        """Serialize the expensive work across pipeline processes.

        Named for the bundle-cache writes it was introduced to protect, and now
        also the one-at-a-time guarantee the box needs: the two routes run
        concurrently, and the source rescue is a ~12 minute pass that will
        starve whichever render it overlaps. Waiting here is not charged against
        Remotion's timeout, which starts inside `_invoke_remotion`.
        """

        raw_lock_path = self.settings.remotion_render_lock_path.expanduser()
        if raw_lock_path.is_symlink() or raw_lock_path.parent.is_symlink():
            raise ValueError("Remotion render lock cannot be a symlink")
        lock_path = raw_lock_path.resolve()
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path.parent.chmod(0o700)
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            await asyncio.to_thread(fcntl.flock, fd, fcntl.LOCK_EX)
            yield
        finally:
            await asyncio.to_thread(fcntl.flock, fd, fcntl.LOCK_UN)
            os.close(fd)

    @staticmethod
    def _parse_render_result(stdout: bytes) -> dict[str, Any] | None:
        """Return the last JSON result line printed by the render bridge."""

        for line in reversed(stdout.decode("utf-8", errors="replace").splitlines()):
            candidate = line.strip()
            if not candidate:
                continue
            try:
                payload = json.loads(candidate)
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict) and "status" in payload:
                return payload
        return None

    @staticmethod
    def _cleanup(*paths: Path) -> None:
        """Best-effort removal of intermediate render inputs (keeps the output)."""

        for path in paths:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
