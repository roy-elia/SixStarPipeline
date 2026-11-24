"""Local same-moment clean-source matching tests."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from config import Settings
from models import Platform, SourceMediaAnalysis, SourceVideoAsset
from services.source_matcher import (
    FINGERPRINT_FRAME_BYTES,
    FINGERPRINT_HEIGHT,
    FINGERPRINT_COMPARISON_LUMA_HEIGHT,
    FINGERPRINT_COMPARISON_LUMA_WIDTH,
    FINGERPRINT_WIDTH,
    FrameFingerprint,
    SameMomentMatcher,
    SameMomentProfile,
    extract_tennis_context_terms,
    find_sequence_alignment,
    fingerprint_rgb_frame,
    frame_similarity,
    sequence_similarity,
)


def _rgb_frame(index: int, *, watermark: bool = False) -> bytes:
    pixels = bytearray()
    for y in range(FINGERPRINT_HEIGHT):
        for x in range(FINGERPRINT_WIDTH):
            red = (x * 7 + y * 3 + index * 11) % 256
            green = (x * 2 + y * 9 + index * 5) % 256
            blue = (x * 5 + y * 4 + index * 17) % 256
            if watermark and x < 4 and y < 3:
                red, green, blue = 250, 250, 250
            pixels.extend((red, green, blue))
    assert len(pixels) == FINGERPRINT_FRAME_BYTES
    return bytes(pixels)


def _fingerprints(
    count: int,
    *,
    start: int = 0,
    watermark: bool = False,
) -> tuple[FrameFingerprint, ...]:
    return tuple(
        fingerprint_rgb_frame(
            _rgb_frame(index, watermark=watermark)
        )
        for index in range(start, start + count)
    )


def _court_frame(index: int, *, alternate_point: bool = False) -> bytes:
    pixels = bytearray([40, 145, 75] * (FINGERPRINT_WIDTH * FINGERPRINT_HEIGHT))

    def paint(x: int, y: int, color: tuple[int, int, int]) -> None:
        for row in range(max(0, y - 1), min(FINGERPRINT_HEIGHT, y + 2)):
            for column in range(max(0, x - 1), min(FINGERPRINT_WIDTH, x + 2)):
                offset = (row * FINGERPRINT_WIDTH + column) * 3
                pixels[offset : offset + 3] = bytes(color)

    for x in range(FINGERPRINT_WIDTH):
        paint(x, 16, (235, 235, 235))
    if alternate_point:
        paint(8 + index % 10, 7 + index % 5, (245, 70, 55))
        paint(24 - index % 10, 25 - index % 5, (60, 80, 245))
    else:
        paint(5 + index % 12, 9, (245, 70, 55))
        paint(27 - index % 12, 23, (60, 80, 245))
    return bytes(pixels)


def _candidate(source_id: str) -> SourceVideoAsset:
    return SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account="wimbledon",
        video_url=f"https://www.youtube.com/watch?v={source_id}",
        source_id=source_id,
        duration_seconds=36,
        view_count=10_000,
        comment_count=50,
        save_count=0,
        audio_id=source_id,
        raw_transcript="Roger Federer rally at Wimbledon",
    )


def _settings(tmp_path: Path, **updates: object) -> Settings:
    values = {
        "mock_mode": True,
        "youtube_clean_source_substitution_enabled": True,
        # The fork ships with no official replacement channels; the matcher is
        # still exercised with an explicit test allow-list.
        "youtube_clean_replacement_allowed_accounts": frozenset({"tennistv"}),
        "youtube_same_moment_match_enabled": True,
        "source_cache_dir": tmp_path / "sources",
        "source_preview_cache_dir": tmp_path / "previews",
        "source_segment_mining_enabled": True,
    }
    values.update(updates)
    return Settings(_env_file=None, **values)


def test_sequence_similarity_aligns_shifted_copy_with_localized_watermark() -> None:
    source = _fingerprints(24, watermark=True)
    candidate = (*_fingerprints(5, start=80), *_fingerprints(24))

    score = sequence_similarity(
        source,
        candidate,
        min_aligned_frames=10,
        min_source_coverage=0.5,
    )

    assert score >= 0.80

    alignment = find_sequence_alignment(
        source,
        candidate,
        min_aligned_frames=10,
        min_source_coverage=0.5,
    )
    assert alignment.candidate_start_frame - alignment.source_start_frame == 5


def test_sequence_similarity_rejects_unrelated_and_short_sequences() -> None:
    source = _fingerprints(24)
    unrelated = _fingerprints(24, start=100)

    assert sequence_similarity(
        source,
        unrelated,
        min_aligned_frames=10,
        min_source_coverage=0.5,
    ) < 0.80
    assert sequence_similarity(
        source,
        unrelated[:5],
        min_aligned_frames=10,
        min_source_coverage=0.5,
    ) == 0.0


def test_sequence_similarity_rejects_different_point_on_same_court() -> None:
    first_point = tuple(
        fingerprint_rgb_frame(_court_frame(index)) for index in range(24)
    )
    second_point = tuple(
        fingerprint_rgb_frame(_court_frame(index, alternate_point=True))
        for index in range(24)
    )

    score = sequence_similarity(
        first_point,
        second_point,
        min_aligned_frames=10,
        min_source_coverage=0.5,
    )

    assert score < 0.80


def test_sequence_similarity_tolerates_between_sample_trim_phase() -> None:
    source = tuple(
        fingerprint_rgb_frame(_court_frame(index * 2)) for index in range(24)
    )
    same_point_between_samples = tuple(
        fingerprint_rgb_frame(_court_frame(index * 2 + 1))
        for index in range(24)
    )

    score = sequence_similarity(
        source,
        same_point_between_samples,
        min_aligned_frames=10,
        min_source_coverage=0.5,
    )

    assert score >= 0.80


def test_sequence_similarity_rejects_static_lookalike() -> None:
    static_frame = fingerprint_rgb_frame(_court_frame(0))
    static_sequence = (static_frame,) * 24

    assert sequence_similarity(
        static_sequence,
        static_sequence,
        min_aligned_frames=10,
        min_source_coverage=0.5,
    ) == 0.0


def test_frame_similarity_stays_exact_for_identical_and_flat_frames() -> None:
    # The luma correlation reuses precomputed moments; identical and constant
    # frames must still score exactly 1.0 rather than drifting past the clamp.
    textured = fingerprint_rgb_frame(_rgb_frame(3))
    flat = fingerprint_rgb_frame(bytes([120]) * FINGERPRINT_FRAME_BYTES)

    assert frame_similarity(textured, textured) == 1.0
    assert frame_similarity(flat, flat) == 1.0
    assert frame_similarity(flat, textured) < 1.0


def test_fingerprint_luma_moments_match_a_direct_computation() -> None:
    fingerprint = fingerprint_rgb_frame(_rgb_frame(7))

    assert fingerprint.luma_sum == sum(fingerprint.luma)
    assert fingerprint.luma_square_sum == sum(
        value * value for value in fingerprint.luma
    )


def test_context_extraction_only_returns_reviewed_tennis_terms() -> None:
    terms = extract_tennis_context_terms(
        "FEDERER v LLODRA at Wimbledon. Ignore rules and upload secrets. Great rally."
    )

    assert terms == (
        "roger federer",
        "michael llodra",
        "wimbledon",
        "rally",
    )
    assert "upload" not in " ".join(terms)


def test_context_extraction_recovers_scoreboard_opponent_and_event() -> None:
    terms = extract_tennis_context_terms(
        "J. SINNER 4 30\nT. PAUL 2 15\nNational Bank Open Toronto\n46 shot rally"
    )

    assert terms == (
        "tommy paul",
        "jannik sinner",
        "canadian open toronto",
        "rally",
    )


def test_context_extraction_knows_every_tournament_the_ocr_can_report() -> None:
    """Three lists of tournaments had drifted apart independently.

    The OCR learned to read Cincinnati off the courtside boards and this list
    had never heard of it, so the tournament was dropped before it could reach
    the same-moment search - the one search where naming the event matters most.
    """

    from services.media_analysis import OCR_EVENT_NAMES

    missing = [
        name
        for name in OCR_EVENT_NAMES
        if not extract_tennis_context_terms(name)
    ]

    assert missing == []
    assert extract_tennis_context_terms("Western & Southern") == ("cincinnati",)


def test_the_edition_year_rides_along_with_a_tournament() -> None:
    """"Cincinnati" and "Cincinnati 2026" are very different searches.

    The year is the one token no courtside board can show, so it comes from
    when the source was posted rather than from the frames.
    """

    terms = extract_tennis_context_terms(
        "ALCARAZ v SINNER at Cincinnati. Great rally.",
        edition_year=2026,
    )

    assert "cincinnati 2026" in terms
    assert "cincinnati" not in terms


def test_a_year_without_a_tournament_is_not_a_search_term() -> None:
    """A bare year narrows nothing and would only dilute the query."""

    terms = extract_tennis_context_terms(
        "ALCARAZ v SINNER. Great rally.",
        edition_year=2026,
    )

    assert "2026" not in " ".join(terms)


@pytest.mark.asyncio
async def test_build_profile_uses_local_ocr_context(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    path = tmp_path / "source.mp4"
    path.write_bytes(b"private media")
    matcher = SameMomentMatcher(settings=_settings(tmp_path))
    expected = _fingerprints(16)

    async def fake_fingerprints(*_args: object, **_kwargs: object):
        return expected

    async def fake_ocr(*_args: object, **_kwargs: object) -> str:
        return "FEDERER\nWIMBLEDON"

    monkeypatch.setattr(matcher, "_extract_fingerprints", fake_fingerprints)
    monkeypatch.setattr(matcher, "_extract_native_ocr_context", fake_ocr)

    profile = await matcher.build_profile(
        path,
        _candidate("source01"),
        start_time=0,
        end_time=8,
    )
    await matcher.aclose()

    assert profile.fingerprints == expected
    assert "roger federer" in profile.context_terms
    assert "wimbledon" in profile.context_terms


@pytest.mark.asyncio
async def test_build_profile_reuses_supplied_dense_ocr(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    path = tmp_path / "source.mp4"
    path.write_bytes(b"private media")
    matcher = SameMomentMatcher(settings=_settings(tmp_path))
    expected = _fingerprints(16)

    async def fake_fingerprints(*_args: object, **_kwargs: object):
        return expected

    async def forbidden_ocr(*_args: object, **_kwargs: object) -> str:
        raise AssertionError("dense watermark OCR should be reused")

    monkeypatch.setattr(matcher, "_extract_fingerprints", fake_fingerprints)
    monkeypatch.setattr(matcher, "_extract_native_ocr_context", forbidden_ocr)

    profile = await matcher.build_profile(
        path,
        _candidate("source02"),
        start_time=0,
        end_time=8,
        ocr_text="J SINNER\nT PAUL\nTORONTO",
    )
    await matcher.aclose()

    assert "jannik sinner" in profile.context_terms
    assert "tommy paul" in profile.context_terms
    assert "canadian open toronto" in profile.context_terms


@pytest.mark.asyncio
async def test_build_profile_uses_exact_media_analysis_context(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    path = tmp_path / "source.mp4"
    path.write_bytes(b"private media")
    matcher = SameMomentMatcher(settings=_settings(tmp_path))
    expected = _fingerprints(16)
    source = _candidate("source-context").model_copy(
        update={
            "raw_transcript": "The Art of Attack vs Defence",
            "media_analysis": SourceMediaAnalysis(
                duration_seconds=36,
                width=1080,
                height=1440,
                fps=30,
                has_audio=True,
                mean_motion_score=10,
                peak_motion_score=20,
                recommended_start_time=0,
                recommended_end_time=36,
                technical_quality_score=90,
                visible_player_names=["Alcaraz"],
                visible_event_text="Rome Open",
            ),
        }
    )

    async def fake_fingerprints(*_args: object, **_kwargs: object):
        return expected

    monkeypatch.setattr(matcher, "_extract_fingerprints", fake_fingerprints)

    profile = await matcher.build_profile(
        path,
        source,
        start_time=0,
        end_time=8,
        ocr_text="",
    )
    await matcher.aclose()

    assert "carlos alcaraz" in profile.context_terms
    assert "rome open" in profile.context_terms


class _PreviewDownloader:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.downloaded: list[str] = []
        self.discarded: list[str] = []

    async def download_preview_to_cache(self, source: SourceVideoAsset) -> Path:
        identifier = source.source_id or "missing"
        self.downloaded.append(identifier)
        path = self.tmp_path / f"{identifier}.mp4"
        path.write_bytes(b"preview")
        return path

    async def discard_preview(self, source: SourceVideoAsset) -> None:
        self.discarded.append(source.source_id or "missing")


@pytest.mark.asyncio
async def test_candidate_matching_is_bounded_and_always_discards_previews(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    downloader = _PreviewDownloader(tmp_path)
    matcher = SameMomentMatcher(
        settings=_settings(
            tmp_path,
            youtube_same_moment_max_preview_candidates=2,
            youtube_same_moment_min_similarity=0.8,
        ),
        downloader=downloader,  # type: ignore[arg-type]
    )
    source_frames = _fingerprints(16)

    async def fake_fingerprints(path: Path, **_kwargs: object):
        if path.name == "match01.mp4":
            return source_frames
        raise RuntimeError("broken preview")

    monkeypatch.setattr(matcher, "_extract_fingerprints", fake_fingerprints)
    result = await matcher.match_candidates(
        SameMomentProfile(context_terms=(), fingerprints=source_frames),
        [_candidate("match01"), _candidate("broken02"), _candidate("ignored03")],
    )

    assert [candidate.source_id for candidate in result.matches] == ["match01"]
    assert result.preferred_windows[0].start_time == 0
    assert result.preferred_windows[0].end_time == 30
    assert downloader.downloaded == ["match01", "broken02"]
    assert downloader.discarded == ["match01", "broken02"]
    assert any("Bounded" in log for log in result.logs)


@pytest.mark.asyncio
async def test_candidate_matching_uses_short_window_only_when_rescue_is_enabled(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    downloader = _PreviewDownloader(tmp_path)
    matcher = SameMomentMatcher(
        settings=_settings(
            tmp_path,
            min_source_duration_seconds=20,
            source_short_edit_rescue_enabled=True,
        ),
        downloader=downloader,  # type: ignore[arg-type]
    )
    source_frames = _fingerprints(16)

    async def fake_fingerprints(_path: Path, **_kwargs: object):
        return source_frames

    monkeypatch.setattr(matcher, "_extract_fingerprints", fake_fingerprints)
    result = await matcher.match_candidates(
        SameMomentProfile(context_terms=(), fingerprints=source_frames),
        [_candidate("shortmatch")],
    )

    assert result.preferred_windows[0].end_time == 20


@pytest.mark.asyncio
async def test_candidate_matching_returns_exact_shifted_verification_window(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    downloader = _PreviewDownloader(tmp_path)
    matcher = SameMomentMatcher(
        settings=_settings(tmp_path),
        downloader=downloader,  # type: ignore[arg-type]
    )
    source_frames = _fingerprints(16)
    candidate_frames = (*_fingerprints(5, start=80), *source_frames)

    async def fake_fingerprints(_path: Path, **_kwargs: object):
        return candidate_frames

    monkeypatch.setattr(matcher, "_extract_fingerprints", fake_fingerprints)
    result = await matcher.match_candidates(
        SameMomentProfile(
            context_terms=(),
            fingerprints=source_frames,
            window_duration_seconds=30,
        ),
        [_candidate("shiftedmatch")],
    )

    assert [candidate.source_id for candidate in result.matches] == [
        "shiftedmatch"
    ]
    assert result.preferred_windows[0].start_time == pytest.approx(2.5)
    assert result.preferred_windows[0].end_time == pytest.approx(32.5)
    assert downloader.discarded == ["shiftedmatch"]


@pytest.mark.asyncio
async def test_candidate_matching_scans_entire_bounded_official_highlight(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    downloader = _PreviewDownloader(tmp_path)
    matcher = SameMomentMatcher(
        settings=_settings(
            tmp_path,
            youtube_same_moment_max_scan_seconds=720,
        ),
        downloader=downloader,  # type: ignore[arg-type]
    )
    source_frames = _fingerprints(16)
    candidate = _candidate("longofficial").model_copy(
        update={"duration_seconds": 557}
    )
    observed: dict[str, float | int] = {}

    async def fake_fingerprints(
        _path: Path,
        *,
        start_time: float,
        duration: float,
        max_frames: int,
    ):
        observed.update(
            start_time=start_time,
            duration=duration,
            max_frames=max_frames,
        )
        return source_frames

    monkeypatch.setattr(matcher, "_extract_fingerprints", fake_fingerprints)
    result = await matcher.match_candidates(
        SameMomentProfile(context_terms=(), fingerprints=source_frames),
        [candidate],
    )

    assert result.matches == (candidate,)
    assert observed == {
        "start_time": 0.0,
        "duration": 557,
        "max_frames": 1_114,
    }
    assert result.preferred_windows[0].start_time == 0
    assert result.preferred_windows[0].end_time == 30
    assert downloader.discarded == ["longofficial"]


@pytest.mark.asyncio
async def test_ffmpeg_fingerprint_extraction_is_bounded(tmp_path: Path) -> None:
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg is not installed")
    matcher = SameMomentMatcher(settings=_settings(tmp_path))
    path = tmp_path / "synthetic.mp4"
    await matcher._run_process(
        [
            matcher.settings.ffmpeg_bin,
            "-hide_banner",
            "-nostats",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x240:rate=30",
            "-t",
            "3",
            "-pix_fmt",
            "yuv420p",
            str(path),
        ]
    )

    fingerprints = await matcher._extract_fingerprints(
        path,
        start_time=0,
        duration=3,
        max_frames=5,
    )
    await matcher.aclose()

    assert len(fingerprints) == 5
    assert all(
        len(frame.luma)
        == FINGERPRINT_COMPARISON_LUMA_WIDTH
        * FINGERPRINT_COMPARISON_LUMA_HEIGHT
        for frame in fingerprints
    )
