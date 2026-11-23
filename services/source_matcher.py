"""Local same-moment matching for clean-source substitution."""

from __future__ import annotations

import asyncio
import math
import re
import shutil
import sys
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Sequence
from uuid import uuid4

from config import Settings, get_settings
from models import (
    PREFERRED_TARGET_RENDER_SECONDS,
    SourceVideoAsset,
)
from services.downloader import SourceDownloadService
from services.subprocess_security import communicate_with_cleanup, spawn_process
from services.tennis_calendar import OCR_EVENT_ALIASES, OCR_EVENT_NAMES


FINGERPRINT_WIDTH = 33
FINGERPRINT_HEIGHT = 32
FINGERPRINT_LUMA_WIDTH = FINGERPRINT_WIDTH - 1
FINGERPRINT_COMPARISON_LUMA_WIDTH = FINGERPRINT_LUMA_WIDTH // 2
FINGERPRINT_COMPARISON_LUMA_HEIGHT = FINGERPRINT_HEIGHT // 2
FINGERPRINT_EDGE_BITS = FINGERPRINT_LUMA_WIDTH * FINGERPRINT_HEIGHT
FINGERPRINT_FRAME_BYTES = FINGERPRINT_WIDTH * FINGERPRINT_HEIGHT * 3
FINGERPRINT_SAMPLE_FPS = 2.0
OCR_FRAME_COUNT = 8
OCR_MAX_WIDTH = 720
MAX_OCR_OUTPUT_BYTES = 32 * 1024
MIN_CONTEXT_TERM_LENGTH = 3

PLAYER_CONTEXT = {
    "alcaraz": "carlos alcaraz",
    "auger aliassime": "felix auger aliassime",
    "berrettini": "matteo berrettini",
    "borg": "bjorn borg",
    "bublik": "alexander bublik",
    "cobolli": "flavio cobolli",
    "de minaur": "alex de minaur",
    "dimitrov": "grigor dimitrov",
    "djokovic": "novak djokovic",
    "draper": "jack draper",
    "fils": "arthur fils",
    "federer": "roger federer",
    "fonseca": "joao fonseca",
    "fritz": "taylor fritz",
    "hewitt": "lleyton hewitt",
    "khachanov": "karen khachanov",
    "kyrgios": "nick kyrgios",
    "llodra": "michael llodra",
    "machac": "tomas machac",
    "medvedev": "daniil medvedev",
    "monfils": "gael monfils",
    "murray": "andy murray",
    "musetti": "lorenzo musetti",
    "nadal": "rafael nadal",
    "paul": "tommy paul",
    "rune": "holger rune",
    "ruud": "casper ruud",
    "sampras": "pete sampras",
    "shelton": "ben shelton",
    "sinner": "jannik sinner",
    "tsitsipas": "stefanos tsitsipas",
    "tien": "learner tien",
    "zverev": "alexander zverev",
}
#: Where the phrase that searches best differs from the tournament's own name.
#: Everything else searches well under the name the OCR reports.
_EVENT_SEARCH_PHRASES = {
    "Toronto": "canadian open toronto",
    "Roland Garros": "roland garros",
    "Queen's Club": "queens club london",
}
#: Extra spellings that never appear on a court but do appear in the titles and
#: transcripts this also reads.
_EXTRA_EVENT_TOKENS = {
    "montreal": "canadian open montreal",
    "rogers cup": "canadian open toronto",
}


def _build_event_context() -> dict[str, str]:
    """Derive the search vocabulary from what the OCR can actually report.

    This was a third hand-maintained list of tournaments, and all three had
    drifted apart: the OCR learned to read Cincinnati off the courtside boards
    while this one had never heard of it, so the tournament was dropped before
    reaching the same-moment search - the search where naming the event matters
    most. Deriving it means a tournament the detector can read is a tournament
    this can use.
    """

    context: dict[str, str] = {}
    for name in OCR_EVENT_NAMES:
        canonical = _EVENT_SEARCH_PHRASES.get(name, name.casefold())
        for label in (name, *OCR_EVENT_ALIASES[name]):
            spaced = re.sub(r"[^a-z0-9]+", " ", label.casefold()).strip()
            if len(spaced) >= MIN_CONTEXT_TERM_LENGTH:
                context[spaced] = canonical
            compact = spaced.replace(" ", "")
            if compact != spaced and len(compact) >= MIN_CONTEXT_TERM_LENGTH:
                context[compact] = canonical
    context.update(_EXTRA_EVENT_TOKENS)
    return context


EVENT_CONTEXT = _build_event_context()
ACTION_CONTEXT = {
    "backhand",
    "forehand",
    "lob",
    "match point",
    "passing shot",
    "point",
    "rally",
    "reaction",
    "return",
    "serve",
    "tiebreak",
    "tweener",
    "volley",
    "winner",
}


@dataclass(frozen=True)
class FrameFingerprint:
    """Compact visual signature for one low-resolution video frame."""

    edge_hash: int
    luma: bytes
    mean_rgb: tuple[int, int, int]
    # Alignment compares every source frame against every candidate frame, so
    # the luma moments are derived once here instead of on each comparison.
    luma_sum: int = field(init=False, repr=False, compare=False)
    luma_square_sum: int = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "luma_sum", sum(self.luma))
        object.__setattr__(
            self,
            "luma_square_sum",
            sum(value * value for value in self.luma),
        )


@dataclass(frozen=True)
class SameMomentProfile:
    """Non-publishable evidence retained after a branded source is deleted."""

    context_terms: tuple[str, ...]
    fingerprints: tuple[FrameFingerprint, ...]
    window_duration_seconds: float | None = None


@dataclass(frozen=True)
class SameMomentWindow:
    """Verified timestamp interval for one official source candidate."""

    source_key: str
    start_time: float
    end_time: float
    similarity: float


@dataclass(frozen=True)
class SequenceAlignment:
    """Best contiguous alignment between source and candidate fingerprints."""

    score: float
    source_start_frame: int
    candidate_start_frame: int
    aligned_frames: int


@dataclass(frozen=True)
class SameMomentMatchResult:
    """Verified clean candidates and bounded local audit messages."""

    matches: tuple[SourceVideoAsset, ...]
    logs: tuple[str, ...]
    preferred_windows: tuple[SameMomentWindow, ...] = ()


class SameMomentMatcher:
    """Match official previews to a rejected source without cloud inference."""

    def __init__(
        self,
        settings: Settings | None = None,
        downloader: SourceDownloadService | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._downloader = downloader or SourceDownloadService(settings=self.settings)
        self._owns_downloader = downloader is None

    async def __aenter__(self) -> "SameMomentMatcher":
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_downloader:
            await self._downloader.aclose()

    async def build_profile(
        self,
        path: Path,
        source: SourceVideoAsset,
        *,
        start_time: float,
        end_time: float,
        ocr_text: str | None = None,
    ) -> SameMomentProfile:
        """Create bounded local evidence before the branded file is discarded."""

        self._validate_media_path(path)
        duration = end_time - start_time
        if start_time < 0 or duration <= 0:
            raise ValueError("same-moment source window must be positive")
        max_frames = max(
            self.settings.youtube_same_moment_min_aligned_frames,
            math.ceil(duration * FINGERPRINT_SAMPLE_FPS),
        )
        fingerprint_task = self._extract_fingerprints(
            path,
            start_time=start_time,
            duration=duration,
            max_frames=max_frames,
        )
        if ocr_text is None:
            fingerprints, resolved_ocr_text = await asyncio.gather(
                fingerprint_task,
                self._extract_native_ocr_context(
                    path,
                    start_time=start_time,
                    duration=duration,
                ),
            )
        else:
            fingerprints = await fingerprint_task
            resolved_ocr_text = ocr_text
        if len(fingerprints) < self.settings.youtube_same_moment_min_aligned_frames:
            raise ValueError("too few source frames for same-moment verification")
        assessment_summary = ""
        visible_context = ""
        if (
            source.media_analysis is not None
            and source.media_analysis.visual_assessment is not None
        ):
            assessment_summary = source.media_analysis.visual_assessment.summary
        if source.media_analysis is not None:
            visible_context = " ".join(
                (
                    *source.media_analysis.visible_player_names,
                    source.media_analysis.visible_event_text or "",
                )
            ).strip()
        context_terms = extract_tennis_context_terms(
            " ".join(
                part
                for part in (
                    source.raw_transcript,
                    source.audio_id,
                    assessment_summary,
                    visible_context,
                    resolved_ocr_text,
                )
                if part
            ),
            # The edition a repost belongs to is the edition it was posted from.
            edition_year=(
                source.published_at.year if source.published_at is not None else None
            ),
        )
        return SameMomentProfile(
            context_terms=context_terms,
            fingerprints=fingerprints,
            window_duration_seconds=duration,
        )

    async def match_candidates(
        self,
        profile: SameMomentProfile,
        candidates: Sequence[SourceVideoAsset],
    ) -> SameMomentMatchResult:
        """Return only candidates whose previews contain the same visual sequence."""

        matches: list[tuple[float, SourceVideoAsset, SameMomentWindow]] = []
        logs: list[str] = []
        bounded = list(candidates)[
            : self.settings.youtube_same_moment_max_preview_candidates
        ]
        if len(candidates) > len(bounded):
            logs.append(
                "Bounded same-moment preview comparison to "
                f"{len(bounded)} official candidates."
            )
        for candidate in bounded:
            identifier = candidate.source_id or candidate.origin_account
            preview_acquired = False
            try:
                preview_path = await self._downloader.download_preview_to_cache(
                    candidate
                )
                preview_acquired = True
                scan_seconds = min(
                    candidate.duration_seconds
                    or self.settings.youtube_same_moment_max_scan_seconds,
                    self.settings.youtube_same_moment_max_scan_seconds,
                )
                fingerprints = await self._extract_fingerprints(
                    preview_path,
                    start_time=0.0,
                    duration=scan_seconds,
                    max_frames=math.ceil(scan_seconds * FINGERPRINT_SAMPLE_FPS),
                )
                # Alignment is a dense |source|x|candidate| comparison; keep it
                # off the event loop so concurrent route work is not stalled.
                alignment = await asyncio.to_thread(
                    find_sequence_alignment,
                    profile.fingerprints,
                    fingerprints,
                    min_aligned_frames=(
                        self.settings.youtube_same_moment_min_aligned_frames
                    ),
                    min_source_coverage=(
                        self.settings.youtube_same_moment_min_source_coverage
                    ),
                )
                similarity = alignment.score
                if similarity >= self.settings.youtube_same_moment_min_similarity:
                    minimum_render_seconds = (
                        self.settings.source_short_edit_rescue_min_seconds
                        if self.settings.source_short_edit_rescue_enabled
                        else PREFERRED_TARGET_RENDER_SECONDS
                    )
                    window_duration = (
                        profile.window_duration_seconds
                        or max(
                            minimum_render_seconds,
                            len(profile.fingerprints) / FINGERPRINT_SAMPLE_FPS,
                        )
                    )
                    window_start = max(
                        0.0,
                        (
                            alignment.candidate_start_frame
                            - alignment.source_start_frame
                        )
                        / FINGERPRINT_SAMPLE_FPS,
                    )
                    window_end = min(scan_seconds, window_start + window_duration)
                    if window_end - window_start < minimum_render_seconds:
                        logs.append(
                            f"Rejected official candidate {identifier}: its verified "
                            "same-moment interval was too short to render."
                        )
                        continue
                    preferred_window = SameMomentWindow(
                        source_key=candidate.source_id or str(candidate.video_url),
                        start_time=window_start,
                        end_time=window_end,
                        similarity=similarity,
                    )
                    matches.append((similarity, candidate, preferred_window))
                    logs.append(
                        f"Verified same-moment official candidate {identifier} "
                        f"locally at {similarity:.3f} similarity in the "
                        f"{window_start:.1f}-{window_end:.1f}s interval."
                    )
                else:
                    logs.append(
                        f"Rejected official candidate {identifier}: local visual "
                        f"similarity {similarity:.3f} was below the same-moment gate."
                    )
            except Exception as exc:  # noqa: BLE001 - one candidate cannot fail the pool
                logs.append(
                    f"Could not verify official candidate {identifier} with local "
                    f"preview matching ({exc.__class__.__name__})."
                )
            finally:
                if preview_acquired:
                    await self._downloader.discard_preview(candidate)

        matches.sort(
            key=lambda item: (item[0], item[1].engagement_score),
            reverse=True,
        )
        return SameMomentMatchResult(
            matches=tuple(candidate for _score, candidate, _window in matches),
            logs=tuple(logs),
            preferred_windows=tuple(window for _score, _candidate, window in matches),
        )

    @staticmethod
    def enrich_source_context(
        source: SourceVideoAsset,
        profile: SameMomentProfile,
    ) -> SourceVideoAsset:
        """Prepend only allowlisted tennis entities to the metadata search seed."""

        if not profile.context_terms:
            return source
        context = " ".join(profile.context_terms)
        return source.model_copy(
            update={"raw_transcript": f"{context} {source.raw_transcript}".strip()}
        )

    async def _extract_fingerprints(
        self,
        path: Path,
        *,
        start_time: float,
        duration: float,
        max_frames: int,
    ) -> tuple[FrameFingerprint, ...]:
        if duration <= 0 or max_frames < 1:
            raise ValueError("fingerprint extraction requires a positive window")
        filter_graph = (
            f"fps={FINGERPRINT_SAMPLE_FPS:.3f},"
            f"scale={FINGERPRINT_WIDTH}:{FINGERPRINT_HEIGHT}:"
            "force_original_aspect_ratio=increase:flags=bilinear,"
            f"crop={FINGERPRINT_WIDTH}:{FINGERPRINT_HEIGHT},format=rgb24"
        )
        command = [
            self.settings.ffmpeg_bin,
            "-hide_banner",
            "-nostats",
            "-loglevel",
            "error",
            "-ss",
            f"{start_time:.3f}",
            "-t",
            f"{duration:.3f}",
            "-i",
            str(path),
            "-vf",
            filter_graph,
            "-frames:v",
            str(max_frames),
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "pipe:1",
        ]
        stdout, stderr = await self._run_process(command)
        if len(stdout) % FINGERPRINT_FRAME_BYTES != 0:
            raise ValueError("FFmpeg returned a partial fingerprint frame")
        frame_count = len(stdout) // FINGERPRINT_FRAME_BYTES
        if frame_count > max_frames:
            raise ValueError("FFmpeg exceeded the fingerprint frame bound")
        fingerprints = tuple(
            fingerprint_rgb_frame(
                stdout[offset : offset + FINGERPRINT_FRAME_BYTES]
            )
            for offset in range(0, len(stdout), FINGERPRINT_FRAME_BYTES)
        )
        if not fingerprints:
            detail = stderr.decode("utf-8", errors="replace")[:200]
            raise ValueError(f"FFmpeg produced no fingerprint frames: {detail}")
        return fingerprints

    async def _extract_native_ocr_context(
        self,
        path: Path,
        *,
        start_time: float,
        duration: float,
    ) -> str:
        tesseract = shutil.which("tesseract")
        swift = Path("/usr/bin/swift")
        script = Path(__file__).with_name("macos_vision_ocr.swift").resolve()
        swift_available = (
            sys.platform == "darwin" and swift.is_file() and script.is_file()
        )
        if not tesseract and not swift_available:
            return ""
        cache_root = self.settings.source_cache_dir.expanduser()
        if cache_root.is_symlink():
            raise ValueError("source cache directory must not be a symlink")
        frame_dir = cache_root.resolve() / f".same-moment-ocr-{uuid4().hex}"
        frame_dir.mkdir(parents=True, exist_ok=False)
        frame_dir.chmod(0o700)
        try:
            frame_pattern = frame_dir / "context-%02d.jpg"
            command = [
                self.settings.ffmpeg_bin,
                "-hide_banner",
                "-nostats",
                "-loglevel",
                "error",
                "-ss",
                f"{start_time:.3f}",
                "-t",
                f"{duration:.3f}",
                "-i",
                str(path),
                "-vf",
                (
                    f"fps={OCR_FRAME_COUNT / duration:.8f},"
                    f"scale={OCR_MAX_WIDTH}:-2:"
                    "force_original_aspect_ratio=decrease:flags=bilinear"
                ),
                "-frames:v",
                str(OCR_FRAME_COUNT),
                "-q:v",
                "3",
                str(frame_pattern),
            ]
            await self._run_process(command)
            frames = sorted(frame_dir.glob("context-*.jpg"))
            if not frames:
                return ""
            for frame in frames:
                frame.chmod(0o600)
            if tesseract:
                outputs: list[str] = []
                for frame in frames:
                    for page_mode in ("6", "11"):
                        try:
                            stdout, _stderr = await self._run_process(
                                [
                                    tesseract,
                                    str(frame),
                                    "stdout",
                                    "--psm",
                                    page_mode,
                                ]
                            )
                        except (RuntimeError, ValueError):
                            continue
                        outputs.append(stdout.decode("utf-8", errors="replace"))
                if outputs:
                    return "\n".join(outputs)[:MAX_OCR_OUTPUT_BYTES]
            if swift_available:
                stdout, _stderr = await self._run_process(
                    [str(swift), str(script), *(str(frame) for frame in frames)]
                )
                return stdout[:MAX_OCR_OUTPUT_BYTES].decode(
                    "utf-8", errors="replace"
                )
            return ""
        finally:
            shutil.rmtree(frame_dir, ignore_errors=True)

    async def _run_process(self, command: list[str]) -> tuple[bytes, bytes]:
        process = await spawn_process(command)
        stdout, stderr = await communicate_with_cleanup(
            process,
            timeout_seconds=self.settings.source_vision_timeout_seconds,
            timeout_message="same-moment local analysis timed out",
        )
        if process.returncode != 0:
            raise RuntimeError(
                "same-moment local process failed: "
                + stderr.decode("utf-8", errors="replace")[:300]
            )
        return stdout, stderr

    @staticmethod
    def _validate_media_path(path: Path) -> None:
        if path.is_symlink() or not path.is_file():
            raise ValueError("same-moment source must be a regular file")


def extract_tennis_context_terms(
    text: str,
    *,
    edition_year: int | None = None,
) -> tuple[str, ...]:
    """Return only reviewed tennis entities found in untrusted OCR/metadata.

    A tournament is dated when the caller knows which edition this is. The year
    is never on a court, so it comes from when the source was posted, and it
    only rides along with a tournament: a bare year narrows nothing and would
    only dilute the query.
    """

    normalized = re.sub(r"[^a-z0-9]+", " ", text.casefold()).strip()
    padded = f" {normalized} "
    terms: list[str] = []
    for token, canonical in PLAYER_CONTEXT.items():
        if f" {token} " in padded:
            terms.append(canonical)
    for token, canonical in EVENT_CONTEXT.items():
        if f" {token} " in padded:
            terms.append(
                f"{canonical} {edition_year}"
                if edition_year is not None
                else canonical
            )
    for action in sorted(ACTION_CONTEXT):
        if f" {action} " in padded:
            terms.append(action)
    return tuple(
        term
        for term in dict.fromkeys(terms)
        if len(term) >= MIN_CONTEXT_TERM_LENGTH
    )[:8]


def fingerprint_rgb_frame(frame: bytes) -> FrameFingerprint:
    """Convert one 33x32 RGB frame into a compact structural signature."""

    if len(frame) != FINGERPRINT_FRAME_BYTES:
        raise ValueError("RGB fingerprint frame has an unexpected size")
    luma_rows: list[list[int]] = []
    red_total = 0
    green_total = 0
    blue_total = 0
    cursor = 0
    for _row in range(FINGERPRINT_HEIGHT):
        row: list[int] = []
        for _column in range(FINGERPRINT_WIDTH):
            red, green, blue = frame[cursor : cursor + 3]
            cursor += 3
            red_total += red
            green_total += green
            blue_total += blue
            row.append((77 * red + 150 * green + 29 * blue) >> 8)
        luma_rows.append(row)

    edge_hash = 0
    luma = bytearray()
    bit_index = 0
    for row_index, row in enumerate(luma_rows):
        if row_index % 2 == 0:
            luma.extend(row[:FINGERPRINT_LUMA_WIDTH:2])
        for column in range(FINGERPRINT_LUMA_WIDTH):
            if row[column] > row[column + 1]:
                edge_hash |= 1 << bit_index
            bit_index += 1
    pixel_count = FINGERPRINT_WIDTH * FINGERPRINT_HEIGHT
    return FrameFingerprint(
        edge_hash=edge_hash,
        luma=bytes(luma),
        mean_rgb=(
            red_total // pixel_count,
            green_total // pixel_count,
            blue_total // pixel_count,
        ),
    )


def frame_similarity(left: FrameFingerprint, right: FrameFingerprint) -> float:
    """Compare structural, luminance, and coarse color evidence for two frames."""

    if len(left.luma) != len(right.luma) or not left.luma:
        return 0.0
    edge_score = 1.0 - (
        (left.edge_hash ^ right.edge_hash).bit_count() / FINGERPRINT_EDGE_BITS
    )
    luma_score = _normalized_luma_correlation(left, right)
    color_distance = sum(
        abs(left_value - right_value)
        for left_value, right_value in zip(left.mean_rgb, right.mean_rgb)
    )
    color_score = 1.0 - color_distance / (3 * 255)
    return max(0.0, min(1.0, 0.45 * edge_score + 0.4 * luma_score + 0.15 * color_score))


def sequence_similarity(
    source: Sequence[FrameFingerprint],
    candidate: Sequence[FrameFingerprint],
    *,
    min_aligned_frames: int,
    min_source_coverage: float,
) -> float:
    """Return the strongest contiguous temporal similarity between two videos."""

    return find_sequence_alignment(
        source,
        candidate,
        min_aligned_frames=min_aligned_frames,
        min_source_coverage=min_source_coverage,
    ).score


def find_sequence_alignment(
    source: Sequence[FrameFingerprint],
    candidate: Sequence[FrameFingerprint],
    *,
    min_aligned_frames: int,
    min_source_coverage: float,
) -> SequenceAlignment:
    """Find the strongest contiguous temporal alignment and its frame offset."""

    if min_aligned_frames < 2:
        raise ValueError("same-moment alignment requires at least two frames")
    if not 0 < min_source_coverage <= 1:
        raise ValueError("same-moment source coverage must be within (0, 1]")
    required = max(
        min_aligned_frames,
        math.ceil(len(source) * min_source_coverage),
    )
    if len(source) < required or len(candidate) < required:
        return SequenceAlignment(0.0, 0, 0, 0)

    frame_scores = [
        [frame_similarity(left, right) for right in candidate]
        for left in source
    ]
    source_motion = [
        _motion_mask(source[index - 1], source[index])
        for index in range(1, len(source))
    ]
    candidate_motion = [
        _motion_mask(candidate[index - 1], candidate[index])
        for index in range(1, len(candidate))
    ]
    minimum_active_transitions = max(1, math.ceil((len(source) - 1) * 0.25))
    if sum(mask != 0 for mask in source_motion) < minimum_active_transitions:
        return SequenceAlignment(0.0, 0, 0, 0)
    best = 0.0
    best_source_start = 0
    best_candidate_start = 0
    minimum_offset = -len(source) + required
    maximum_offset = len(candidate) - required
    for offset in range(minimum_offset, maximum_offset + 1):
        source_start = max(0, -offset)
        candidate_start = max(0, offset)
        diagonal_length = min(
            len(source) - source_start,
            len(candidate) - candidate_start,
        )
        diagonal_frames = [
            frame_scores[source_start + index][candidate_start + index]
            for index in range(diagonal_length)
        ]
        diagonal_motion = [
            _motion_mask_similarity(
                source_motion[source_start + index - 1],
                candidate_motion[candidate_start + index - 1],
            )
            for index in range(1, diagonal_length)
        ]
        frame_prefix = _prefix_sums(diagonal_frames)
        motion_prefix = _prefix_sums(diagonal_motion)
        for window_start in range(diagonal_length - required + 1):
            frame_score = (
                frame_prefix[window_start + required]
                - frame_prefix[window_start]
            ) / required
            motion_end = window_start + required - 1
            motion_score = (
                motion_prefix[motion_end] - motion_prefix[window_start]
            ) / (required - 1)
            score = 0.6 * frame_score + 0.4 * motion_score
            if score > best:
                best = score
                best_source_start = source_start + window_start
                best_candidate_start = candidate_start + window_start
    return SequenceAlignment(
        score=best,
        source_start_frame=best_source_start,
        candidate_start_frame=best_candidate_start,
        aligned_frames=required,
    )


def _normalized_luma_correlation(
    left: FrameFingerprint,
    right: FrameFingerprint,
) -> float:
    count = len(left.luma)
    numerator = (
        sum(
            left_value * right_value
            for left_value, right_value in zip(left.luma, right.luma)
        )
        - left.luma_sum * right.luma_sum / count
    )
    left_energy = left.luma_square_sum - left.luma_sum**2 / count
    right_energy = right.luma_square_sum - right.luma_sum**2 / count
    if left_energy <= 0 or right_energy <= 0:
        return 1.0 if left.luma == right.luma else 0.0
    return max(
        0.0,
        min(1.0, (numerator / math.sqrt(left_energy * right_energy) + 1.0) / 2.0),
    )


def _motion_mask(previous: FrameFingerprint, current: FrameFingerprint) -> int:
    mask = 0
    for index, (previous_value, current_value) in enumerate(
        zip(previous.luma, current.luma)
    ):
        if abs(previous_value - current_value) >= 12:
            mask |= 1 << index
    return mask


def _motion_mask_similarity(source: int, candidate: int) -> float:
    if source == 0 and candidate == 0:
        return 1.0
    if source == 0 or candidate == 0:
        return 0.0
    best_overlap = 0.0
    for vertical_shift in (-1, 0, 1):
        for horizontal_shift in (-1, 0, 1):
            shifted = _shift_motion_mask(
                candidate,
                horizontal=horizontal_shift,
                vertical=vertical_shift,
            )
            union = source | shifted
            if union:
                best_overlap = max(
                    best_overlap,
                    (source & shifted).bit_count() / union.bit_count(),
                )
    return 0.4 * best_overlap + 0.6 * _motion_grid_similarity(source, candidate)


def _shift_motion_mask(mask: int, *, horizontal: int, vertical: int) -> int:
    width = FINGERPRINT_COMPARISON_LUMA_WIDTH
    height = FINGERPRINT_COMPARISON_LUMA_HEIGHT
    full_mask = (1 << (width * height)) - 1
    left_edge = sum(1 << (row * width) for row in range(height))
    right_edge = left_edge << (width - 1)
    shifted = mask
    if horizontal < 0:
        shifted = (shifted & ~left_edge) >> 1
    elif horizontal > 0:
        shifted = (shifted & ~right_edge) << 1
    if vertical < 0:
        shifted >>= width
    elif vertical > 0:
        shifted <<= width
    return shifted & full_mask


@lru_cache(maxsize=2_048)
def _motion_grid(mask: int) -> tuple[int, ...]:
    """Pool a 16x16 motion mask into shift-tolerant 2x2 cells."""

    width = FINGERPRINT_COMPARISON_LUMA_WIDTH
    height = FINGERPRINT_COMPARISON_LUMA_HEIGHT
    cell_size = 2
    values: list[int] = []
    for top in range(0, height, cell_size):
        for left in range(0, width, cell_size):
            count = 0
            for row in range(top, top + cell_size):
                for column in range(left, left + cell_size):
                    count += (mask >> (row * width + column)) & 1
            values.append(count)
    return tuple(values)


def _motion_grid_similarity(source: int, candidate: int) -> float:
    source_grid = _motion_grid(source)
    candidate_grid = _motion_grid(candidate)
    numerator = sum(
        source_value * candidate_value
        for source_value, candidate_value in zip(source_grid, candidate_grid)
    )
    source_energy = sum(value * value for value in source_grid)
    candidate_energy = sum(value * value for value in candidate_grid)
    denominator = math.sqrt(source_energy * candidate_energy)
    return numerator / denominator if denominator else 0.0


def _prefix_sums(values: Sequence[float]) -> list[float]:
    prefix = [0.0]
    for value in values:
        prefix.append(prefix[-1] + value)
    return prefix
