"""Local media and semantic tennis-action gate tests."""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
import shutil

import httpx
import pytest
from tenacity import wait_none

import services.media_analysis as media_analysis_module
from config import Settings
from services.downloader import SourceDownloadService
from models import Platform, SourceMediaAnalysis, SourceVideoAsset, SourceVisualAssessment
from services.media_analysis import (
    CreatorTextConfirmation,
    FOREIGN_WATERMARK_REJECTION_REASON,
    FramingConfirmation,
    HardMediaRequirementError,
    HighlightWindowSelection,
    PointPayoffConfirmation,
    SourceMediaAnalysisService,
    VisionCandidateLimitReached,
    WatermarkConfirmation,
    WindowVisualAssessment,
)
from services.highlight_miner import HighlightWindow
from services.media_analysis_cache import (
    SourceAnalysisFailureBackoff,
    SourceMediaAnalysisCache,
    SourceRejectionCache,
)
from services.quality_benchmark import ReviewDecision
from services.quality_calibration import (
    BenchmarkCase,
    evaluate_source_gate,
    recommend_min_quality_score,
)
from services.source_matcher import FrameFingerprint, SameMomentProfile


def _analysis(*, active_point: bool) -> SourceMediaAnalysis:
    return SourceMediaAnalysis(
        duration_seconds=36,
        width=1920,
        height=1080,
        fps=30,
        bitrate_bps=5_000_000,
        has_audio=True,
        mean_audio_db=-18,
        mean_motion_score=8,
        peak_motion_score=20,
        scene_change_count=1,
        black_frame_ratio=0,
        recommended_start_time=0,
        recommended_end_time=36,
        technical_quality_score=95,
        visual_assessment=SourceVisualAssessment(
            content_type="live_match" if active_point else "interview",
            tennis_court_visible=active_point,
            active_point_visible=active_point,
            multiple_players_visible=active_point,
            shot_exchange_visible=active_point,
            point_payoff_visible=active_point,
            coherent_single_moment=active_point,
            scoreboard_or_match_context_visible=active_point,
            large_obstructive_text=False,
            ranking_or_list_format=False,
            persistent_decorative_text=False,
            foreign_watermark_visible=False,
            video_quality_score=9,
            action_score=9 if active_point else 0,
            vertical_fit_score=8,
            viral_moment_score=8 if active_point else 1,
            summary="Visible competitive rally." if active_point else "Player interview.",
        ),
    )


def _visual_assessment(**updates: object) -> SourceVisualAssessment:
    assessment = _analysis(active_point=True).visual_assessment
    assert assessment is not None
    return assessment.model_copy(update=updates)


def test_visible_player_names_are_exact_bounded_and_deduplicated() -> None:
    payload = _analysis(active_point=True).model_dump(exclude={"quality_score"})
    payload["visible_player_names"] = [
        " Kyrgios ",
        "unknown",
        "kyrgios",
        "Novak Djokovic",
    ]

    assessment = SourceMediaAnalysis.model_validate(payload)

    assert assessment.visible_player_names == ["Kyrgios", "Novak Djokovic"]


def test_noisy_local_ocr_recovers_known_player_and_event_labels() -> None:
    players, event = SourceMediaAnalysisService._parse_ocr_match_context(
        "RGIOS\nJOF OVIC\nTRISBANE"
    )

    assert players == ["Djokovic", "Kyrgios"]
    assert event == "Brisbane"


def test_event_ocr_reads_the_sponsor_board_courts_actually_carry() -> None:
    """Courts spell out the title sponsor, not the tournament.

    Every sampled run left `visible_event_text` empty while OCR was working
    perfectly: on a real cached Cincinnati clip it read "Western & Southern"
    off the courtside boards four frames out of four, and the event list held
    neither that sponsor nor the tournament it belongs to.
    """

    _players, event = SourceMediaAnalysisService._parse_ocr_match_context(
        "Western & Southern\nPut our financial strength behind you."
    )

    assert event == "Cincinnati"


def test_event_ocr_still_reads_a_tournament_named_outright() -> None:
    for text, expected in (
        ("NITTO ATP FINALS", "ATP Finals"),
        ("Mutua Madrid Open", "Madrid Open"),
        ("internazionali bnl d'italia", "Rome Open"),
        ("BNP PARIBAS OPEN", "Indian Wells"),
        ("Rolex Shanghai Masters", "Shanghai"),
    ):
        _players, event = SourceMediaAnalysisService._parse_ocr_match_context(text)
        assert event == expected, f"{text!r} resolved to {event!r}"


def test_advertising_hoardings_do_not_invent_a_tournament() -> None:
    """Boards carry plenty of text; only a known event label may ground one."""

    _players, event = SourceMediaAnalysisService._parse_ocr_match_context(
        "Gerber Life Insurance\nEmirates\nfly better\nWilson"
    )

    assert event is None


def test_event_ocr_requires_two_distinct_timestamp_votes() -> None:
    players, event = SourceMediaAnalysisService._combine_ocr_match_contexts(
        [
            (["Alcaraz"], "Rome Open"),
            (["Alcaraz"], None),
            ([], "Madrid Open"),
            ([], "Madrid Open"),
        ]
    )

    assert players == ["Alcaraz"]
    assert event == "Madrid Open"


def test_a_single_timestamp_grounds_neither_an_event_nor_a_player() -> None:
    """One frame is not evidence, for a name any more than for a tournament.

    Players used to be grounded on a single frame while tournaments needed two.
    That asymmetry was backwards: OCR over broadcast footage is mostly noise,
    and one frame of it is enough to fish out a surname by chance.
    """

    players, event = SourceMediaAnalysisService._combine_ocr_match_contexts(
        [
            (["Djokovic"], "Rome Open"),
            (["Kyrgios"], None),
            ([], None),
            ([], None),
        ]
    )

    assert players == []
    assert event is None


def test_a_name_seen_at_two_timestamps_is_grounding_evidence() -> None:
    """A scoreboard persists across frames; noise does not repeat itself."""

    players, _event = SourceMediaAnalysisService._combine_ocr_match_contexts(
        [
            (["Djokovic"], None),
            (["Djokovic", "Kyrgios"], None),
            ([], None),
            (["Kyrgios"], None),
        ]
    )

    assert players == ["Djokovic", "Kyrgios"]


def test_exact_reviewer_watermark_feedback_overrides_cached_vision() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(mock_mode=True, _env_file=None)
    service._feedback_watermarked_source_keys = frozenset(
        {(Platform.YOUTUBE_SHORTS.value, "reviewed-source")}
    )
    service._feedback_watermarked_accounts = frozenset()
    source = SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account="example_creator_d",
        video_url="https://youtube.com/shorts/reviewed-source",
        source_id="reviewed-source",
        view_count=10,
        comment_count=1,
        save_count=0,
        audio_id="rally",
        raw_transcript="Alcaraz rally",
    )

    updated = service._apply_source_feedback(source, _analysis(active_point=True))

    assert updated.visual_assessment is not None
    assert updated.visual_assessment.foreign_watermark_visible
    assert service._rejection_reason(updated) == FOREIGN_WATERMARK_REJECTION_REASON


@pytest.mark.asyncio
async def test_cached_analysis_without_vision_is_recomputed_when_vision_is_enabled(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    settings = Settings(
        mock_mode=True,
        source_vision_enabled=True,
        source_vision_required=True,
        source_analysis_cache_enabled=True,
        source_min_mean_motion=0,
        _env_file=None,
    )
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = settings
    service._analysis_cache = SourceMediaAnalysisCache(settings)
    service._vision_candidate_count = 0
    source = SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account="example_creator_b",
        video_url="https://youtube.com/shorts/stale-vision-cache",
        source_id="stale-vision-cache",
        view_count=10,
        comment_count=1,
        save_count=0,
        audio_id="rally",
        raw_transcript="A complete tennis point.",
    )
    stale = _analysis(active_point=True).model_copy(update={"visual_assessment": None})
    load_calls = 0
    vision_calls = 0

    def fake_load(_source: SourceVideoAsset, _path: Path) -> SourceMediaAnalysis:
        nonlocal load_calls
        load_calls += 1
        return stale

    async def fake_probe(_path: Path) -> dict[str, object]:
        return {
            "duration_seconds": 36.0,
            "width": 1920,
            "height": 1080,
            "fps": 30.0,
            "bitrate_bps": 5_000_000,
            "has_audio": True,
        }

    async def fake_video_signal(
        _path: Path,
        _duration: float,
        *,
        scan_window: tuple[float, float] | None = None,
    ) -> tuple[list[tuple[float, float]], list[tuple[float, float]], list[float], None]:
        return [(float(index), 8.0) for index in range(36)], [], [], None

    async def fake_audio_signal(
        _path: Path,
        *,
        scan_window: tuple[float, float] | None = None,
    ) -> tuple[float, list[tuple[float, float]]]:
        return -18.0, [(float(index), -18.0) for index in range(36)]

    async def fake_vision(**_kwargs: object) -> SourceVisualAssessment:
        nonlocal vision_calls
        vision_calls += 1
        return _visual_assessment()

    monkeypatch.setattr(service._analysis_cache, "load", fake_load)
    monkeypatch.setattr(service._analysis_cache, "store", lambda *_args: None)
    monkeypatch.setattr(service, "_probe", fake_probe)
    monkeypatch.setattr(service, "_analyze_video_signal", fake_video_signal)
    monkeypatch.setattr(service, "_analyze_audio_signal", fake_audio_signal)
    monkeypatch.setattr(service, "_assess_with_local_vision", fake_vision)

    result = await service.analyze_file(tmp_path / "source.mp4", source)

    assert load_calls == 1
    assert vision_calls == 1
    assert result.visual_assessment is not None


@pytest.mark.asyncio
async def test_cached_verdict_is_reused_only_for_the_same_preferred_window(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    settings = Settings(
        mock_mode=True,
        source_vision_enabled=False,
        source_analysis_cache_enabled=True,
        source_min_mean_motion=0,
        _env_file=None,
    )
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = settings
    service._analysis_cache = SourceMediaAnalysisCache(settings)
    source = SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account="example_creator_b",
        video_url="https://youtube.com/shorts/window-cache",
        source_id="window-cache",
        view_count=10,
        comment_count=1,
        save_count=0,
        audio_id="rally",
        raw_transcript="A complete tennis point.",
    )
    cached = _analysis(active_point=True)
    probe_calls = 0

    async def fake_probe(_path: Path) -> dict[str, object]:
        nonlocal probe_calls
        probe_calls += 1
        raise ValueError("the cached verdict should have been reused")

    monkeypatch.setattr(service._analysis_cache, "load", lambda *_args: cached)
    monkeypatch.setattr(service, "_probe", fake_probe)

    def _window(start: float, end: float) -> HighlightWindow:
        return HighlightWindow(
            start_time=start,
            end_time=end,
            score=1.0,
            mean_motion=8.0,
            peak_motion=20.0,
            mean_audio_db=-18.0,
            peak_audio_db=-10.0,
            scene_change_count=1,
        )

    reused = await service.analyze_file(
        tmp_path / "source.mp4",
        source,
        preferred_window=_window(0.0, 36.0),
    )

    assert reused == cached
    assert probe_calls == 0

    with pytest.raises(ValueError):
        await service.analyze_file(
            tmp_path / "source.mp4",
            source,
            preferred_window=_window(4.0, 40.0),
        )

    assert probe_calls == 1


def test_repeated_account_watermark_feedback_covers_unseen_source() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service._feedback_watermarked_source_keys = frozenset()
    service._feedback_watermarked_accounts = frozenset({"example_creator_d"})
    source = SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account="@Example_Creator_D",
        video_url="https://youtube.com/shorts/unseen-source",
        source_id="unseen-source",
        view_count=10,
        comment_count=1,
        save_count=0,
        audio_id="rally",
        raw_transcript="Sinner rally",
    )

    assert service._source_feedback_reports_watermark(source)


def test_watermark_feedback_overrides_cleanup_account_for_known_mark() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_watermark_cleanup_accounts={"example_creator_d"},
        _env_file=None,
    )
    service._feedback_watermarked_source_keys = frozenset()
    service._feedback_watermarked_accounts = frozenset({"example_creator_d"})
    source = SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account="example_creator_d",
        video_url="https://youtube.com/shorts/coverable-source",
        source_id="coverable-source",
        view_count=10,
        comment_count=1,
        save_count=0,
        audio_id="rally",
        raw_transcript="Sinner rally",
    )
    marked = _analysis(active_point=True)
    assert marked.visual_assessment is not None
    marked = marked.model_copy(
        update={
            "visual_assessment": marked.visual_assessment.model_copy(
                update={"foreign_watermark_visible": True}
            )
        }
    )

    updated = service._apply_source_feedback(source, marked)

    assert updated.visual_assessment is not None
    assert updated.visual_assessment.foreign_watermark_visible
    assert service._rejection_reason(updated) == FOREIGN_WATERMARK_REJECTION_REASON


async def _no_ocr_text(_frame_paths: object) -> str:
    return ""


@pytest.mark.asyncio
async def test_native_ocr_uses_tesseract_only_when_configured(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_creator_text_ocr_engine="tesseract",
        _env_file=None,
    )
    commands: list[list[str]] = []

    async def fake_run(command: list[str]) -> tuple[bytes, bytes]:
        commands.append(command)
        return b"KYRGIOS DJOKOVIC BRISBANE", b""

    monkeypatch.setattr(
        "services.media_analysis.shutil.which",
        lambda name: "/opt/homebrew/bin/tesseract" if name == "tesseract" else None,
    )
    monkeypatch.setattr(service, "_run_process", fake_run)

    output = await service._native_ocr_text([tmp_path / "frame.jpg"])

    assert "KYRGIOS DJOKOVIC BRISBANE" in output
    assert len(commands) == 2
    assert all(command[0] == "/opt/homebrew/bin/tesseract" for command in commands)



def _ocr_service(engine: str) -> SourceMediaAnalysisService:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_creator_text_ocr_engine=engine,
        _env_file=None,
    )
    return service


@pytest.mark.asyncio
async def test_macos_vision_ocr_off_macos_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Returning no text here would read as "no watermark, no caption"."""

    service = _ocr_service("macos_vision")

    async def unreachable(_command: list[str]) -> tuple[bytes, bytes]:
        raise AssertionError("no OCR process may run on an unsupported host")

    monkeypatch.setattr(service, "_run_process", unreachable)
    monkeypatch.setattr(media_analysis_module.sys, "platform", "linux")

    with pytest.raises(media_analysis_module.OcrEngineUnavailableError, match="macOS"):
        await service._native_ocr_text([tmp_path / "frame.jpg"])
    with pytest.raises(media_analysis_module.OcrEngineUnavailableError):
        await service._burned_in_caption_visible([tmp_path / "frame.jpg"])


@pytest.mark.asyncio
async def test_macos_vision_ocr_on_macos_is_unchanged(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    service = _ocr_service("macos_vision")
    commands: list[list[str]] = []

    async def fake_run(command: list[str]) -> tuple[bytes, bytes]:
        commands.append(command)
        return b"@creator", b""

    monkeypatch.setattr(service, "_run_process", fake_run)
    monkeypatch.setattr(media_analysis_module.sys, "platform", "darwin")
    monkeypatch.setattr(media_analysis_module.Path, "is_file", lambda _self: True)

    output = await service._native_ocr_text([tmp_path / "frame.jpg"])

    assert output == "@creator"
    assert commands[0][0] == "/usr/bin/swift"
    assert commands[0][1].endswith("macos_vision_ocr.swift")


@pytest.mark.asyncio
async def test_missing_tesseract_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    service = _ocr_service("tesseract")
    monkeypatch.setattr("services.media_analysis.shutil.which", lambda _name: None)

    with pytest.raises(media_analysis_module.OcrEngineUnavailableError, match="tesseract"):
        await service._native_ocr_text([tmp_path / "frame.jpg"])


def test_ocr_engine_reason_names_the_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    vision = Settings(source_creator_text_ocr_engine="macos_vision", _env_file=None)
    monkeypatch.setattr(media_analysis_module.sys, "platform", "linux")
    assert "set it to tesseract" in (
        media_analysis_module.ocr_engine_unavailable_reason(vision) or ""
    )
    monkeypatch.setattr(media_analysis_module.sys, "platform", "darwin")
    assert media_analysis_module.ocr_engine_unavailable_reason(vision) is None


def test_ocr_engine_error_is_not_swallowed_as_a_frame_failure() -> None:
    """Callers treat ValueError as "this frame had no text"."""

    assert not issubclass(media_analysis_module.OcrEngineUnavailableError, ValueError)


def test_visual_rejection_evidence_is_bounded_and_actionable() -> None:
    analysis = _analysis(active_point=False)
    assessment = analysis.visual_assessment
    assert assessment is not None
    analysis = analysis.model_copy(
        update={
            "visual_assessment": assessment.model_copy(
                update={"summary": "Player\ninterview. " + ("detail " * 100)}
            )
        }
    )

    log = SourceMediaAnalysisService._visual_evidence_log(
        "candidate01",
        analysis,
        preview=True,
    )

    assert "preview candidate01 at 0.0-36.0s" in log
    assert "active_point=False" in log
    assert "shot_exchange=False" in log
    assert "payoff=False" in log
    assert "\n" not in log
    assert len(log) < 500


def _long_source() -> SourceVideoAsset:
    return SourceVideoAsset(
        platform="youtube_shorts",
        origin_account="wimbledon",
        video_url="https://youtube.com/watch?v=longpreview",
        source_id="longpreview",
        duration_seconds=180,
        view_count=500_000,
        comment_count=1_000,
        save_count=0,
        audio_id="longpreview",
        raw_transcript="A complete Alcaraz rally at Wimbledon.",
    )


def _window_analysis(
    *,
    active_point: bool,
    start_time: float = 40.0,
) -> SourceMediaAnalysis:
    return _analysis(active_point=active_point).model_copy(
        update={
            "duration_seconds": 180.0,
            "recommended_start_time": start_time,
            "recommended_end_time": start_time + 36.0,
        }
    )


class _PreviewDownloader:
    def __init__(self, tmp_path) -> None:
        self.preview_path = tmp_path / "preview.mp4"
        self.full_path = tmp_path / "full.mp4"
        self.preview_downloads = 0
        self.full_downloads = 0
        self.preview_discards = 0
        self.full_discards = 0
        self.full_approvals = 0

    def supports_preview(self, _source: SourceVideoAsset) -> bool:
        return True

    def has_fresh_cached_source(self, _source: SourceVideoAsset) -> bool:
        return False

    def has_approved_cached_source(self, _source: SourceVideoAsset) -> bool:
        return False

    async def download_preview_to_cache(self, _source: SourceVideoAsset):
        self.preview_downloads += 1
        return self.preview_path

    async def download_to_cache(self, _source: SourceVideoAsset):
        self.full_downloads += 1
        return self.full_path

    async def discard_preview(self, _source: SourceVideoAsset) -> None:
        self.preview_discards += 1

    async def discard_cached_source(self, _source: SourceVideoAsset) -> None:
        self.full_discards += 1

    async def mark_cached_source_approved(self, _source: SourceVideoAsset) -> None:
        self.full_approvals += 1


def _preview_settings(tmp_path) -> Settings:
    return Settings(
        mock_mode=True,
        source_preview_enabled=True,
        source_preview_cache_dir=tmp_path / "previews",
        source_cache_dir=tmp_path / "sources",
        source_analysis_cache_dir=tmp_path / "analysis-cache",
        source_segment_mining_enabled=True,
        source_segment_max_duration_seconds=240,
        source_vision_enabled=True,
        source_vision_candidate_limit=3,
        source_analysis_min_score=0,
        _env_file=None,
    )


@pytest.mark.asyncio
async def test_rejected_preview_never_acquires_full_quality_source(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    downloader = _PreviewDownloader(tmp_path)
    service = SourceMediaAnalysisService(
        settings=_preview_settings(tmp_path),
        downloader=downloader,
    )

    async def fake_analyze(
        _path,
        _source,
        *,
        preview_mode: bool = False,
        preferred_window: HighlightWindow | None = None,
    ) -> SourceMediaAnalysis:
        assert preview_mode is True
        assert preferred_window is None
        return _window_analysis(active_point=False)

    monkeypatch.setattr(service, "analyze_file", fake_analyze)

    accepted, logs = await service.analyze_candidates([_long_source()])
    await service.aclose()

    assert accepted == []
    assert downloader.preview_downloads == 1
    assert downloader.full_downloads == 0
    assert downloader.preview_discards == 1
    assert any("Rejected source preview" in log for log in logs)


@pytest.mark.asyncio
async def test_passing_preview_revalidates_exact_window_before_caching_source(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    downloader = _PreviewDownloader(tmp_path)
    service = SourceMediaAnalysisService(
        settings=_preview_settings(tmp_path),
        downloader=downloader,
    )
    observed_windows: list[tuple[float, float]] = []

    async def fake_analyze(
        _path,
        _source,
        *,
        preview_mode: bool = False,
        preferred_window: HighlightWindow | None = None,
    ) -> SourceMediaAnalysis:
        if preview_mode:
            assert preferred_window is None
            return _window_analysis(active_point=True, start_time=40.0)
        assert preferred_window is not None
        observed_windows.append(
            (preferred_window.start_time, preferred_window.end_time)
        )
        return _window_analysis(active_point=True, start_time=40.0)

    monkeypatch.setattr(service, "analyze_file", fake_analyze)

    accepted, logs = await service.analyze_candidates([_long_source()])
    await service.aclose()

    assert len(accepted) == 1
    assert observed_windows == [(40.0, 76.0)]
    assert downloader.full_downloads == 1
    assert downloader.preview_discards == 1
    assert downloader.full_discards == 0
    assert downloader.full_approvals == 1
    assert any("exact-window revalidation" in log for log in logs)


@pytest.mark.asyncio
async def test_verified_replacement_window_bypasses_highlight_reselection(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    downloader = _PreviewDownloader(tmp_path)
    service = SourceMediaAnalysisService(
        settings=_preview_settings(tmp_path),
        downloader=downloader,
    )
    requested = HighlightWindow(
        start_time=120,
        end_time=156,
        score=0.91,
        mean_motion=0,
        peak_motion=0,
        mean_audio_db=None,
        peak_audio_db=None,
        scene_change_count=0,
    )
    observed: list[tuple[bool, float, float]] = []

    async def fake_analyze(
        _path,
        _source,
        *,
        preview_mode: bool = False,
        preferred_window: HighlightWindow | None = None,
    ) -> SourceMediaAnalysis:
        assert preferred_window is requested
        observed.append(
            (preview_mode, preferred_window.start_time, preferred_window.end_time)
        )
        return _window_analysis(active_point=True, start_time=120)

    monkeypatch.setattr(service, "analyze_file", fake_analyze)

    result = await service.analyze_candidates_detailed(
        [_long_source()],
        preferred_windows={"longpreview": requested},
    )
    await service.aclose()

    assert len(result.accepted) == 1
    assert observed == [(True, 120, 156), (False, 120, 156)]


@pytest.mark.asyncio
async def test_detailed_analysis_preserves_watermark_rejection_for_recovery(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    downloader = _PreviewDownloader(tmp_path)
    settings = _preview_settings(tmp_path).model_copy(
        update={
            "source_preview_enabled": False,
            "youtube_clean_source_substitution_enabled": True,
            "youtube_same_moment_match_enabled": True,
        }
    )
    service = SourceMediaAnalysisService(settings=settings, downloader=downloader)
    analysis = _analysis(active_point=True)
    assert analysis.visual_assessment is not None
    watermarked_analysis = analysis.model_copy(
        update={
            "visual_assessment": analysis.visual_assessment.model_copy(
                update={"foreign_watermark_visible": True}
            )
        }
    )

    async def fake_analyze(*_args: object, **_kwargs: object) -> SourceMediaAnalysis:
        return watermarked_analysis

    expected_profile = SameMomentProfile(
        context_terms=("roger federer",),
        fingerprints=(FrameFingerprint(0, b"\x00", (0, 0, 0)),),
    )

    async def fake_profile(*_args: object, **_kwargs: object) -> SameMomentProfile:
        assert downloader.full_discards == 0
        return expected_profile

    monkeypatch.setattr(service, "analyze_file", fake_analyze)
    monkeypatch.setattr(service._same_moment_matcher, "build_profile", fake_profile)

    result = await service.analyze_candidates_detailed([_long_source()])
    await service.aclose()

    assert result.accepted == ()
    assert len(result.rejected) == 1
    assert result.rejected[0].source.source_id == "longpreview"
    assert result.rejected[0].source.media_analysis == watermarked_analysis
    assert result.rejected[0].reason == FOREIGN_WATERMARK_REJECTION_REASON
    assert result.rejected[0].match_profile == expected_profile
    assert downloader.full_discards == 1


@pytest.mark.asyncio
async def test_configured_inpainting_accepts_approved_watermarked_source(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    downloader = _PreviewDownloader(tmp_path)
    settings = _preview_settings(tmp_path).model_copy(
        update={
            "source_preview_enabled": False,
            "reviewer_feedback_path": tmp_path / "reviewer_feedback.sqlite",
            "source_rights_confirmed": True,
            "source_watermark_cleanup_accounts": {"example_creator_d"},
            "video_inpainting_backend": "vsr_local",
            "vsr_license_reference": "reviewed-test-license",
        }
    )
    service = SourceMediaAnalysisService(settings=settings, downloader=downloader)
    source = _long_source().model_copy(update={"origin_account": "example_creator_d"})
    analysis = _window_analysis(active_point=True).model_copy(
        update={
            "visual_assessment": _visual_assessment(
                foreign_watermark_visible=True,
            )
        }
    )

    async def fake_analyze(*_args: object, **_kwargs: object) -> SourceMediaAnalysis:
        return analysis

    monkeypatch.setattr(service, "analyze_file", fake_analyze)

    result = await service.analyze_candidates_detailed([source])
    await service.aclose()

    assert len(result.accepted) == 1
    accepted_assessment = result.accepted[0].media_analysis
    assert accepted_assessment is not None
    assert accepted_assessment.visual_assessment is not None
    assert accepted_assessment.visual_assessment.foreign_watermark_visible is True
    assert any("rights-gated watermark repair" in log for log in result.logs)
    assert downloader.full_approvals == 1
    assert downloader.full_discards == 0


@pytest.mark.asyncio
async def test_preview_watermark_profile_is_built_before_preview_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    downloader = _PreviewDownloader(tmp_path)
    settings = _preview_settings(tmp_path).model_copy(
        update={
            "youtube_clean_source_substitution_enabled": True,
            "youtube_same_moment_match_enabled": True,
        }
    )
    service = SourceMediaAnalysisService(settings=settings, downloader=downloader)
    analysis = _window_analysis(active_point=True)
    assert analysis.visual_assessment is not None
    analysis = analysis.model_copy(
        update={
            "visual_assessment": analysis.visual_assessment.model_copy(
                update={"foreign_watermark_visible": True}
            )
        }
    )
    expected_profile = SameMomentProfile(
        context_terms=("wimbledon",),
        fingerprints=(FrameFingerprint(1, b"\x01", (1, 1, 1)),),
    )

    async def fake_analyze(*_args: object, **_kwargs: object) -> SourceMediaAnalysis:
        return analysis

    async def fake_profile(*_args: object, **_kwargs: object) -> SameMomentProfile:
        assert downloader.preview_discards == 0
        return expected_profile

    monkeypatch.setattr(service, "analyze_file", fake_analyze)
    monkeypatch.setattr(service._same_moment_matcher, "build_profile", fake_profile)

    result = await service.analyze_candidates_detailed([_long_source()])
    await service.aclose()

    assert result.accepted == ()
    assert result.rejected[0].match_profile == expected_profile
    assert downloader.preview_discards == 1
    assert downloader.full_downloads == 0


@pytest.mark.asyncio
async def test_profile_failure_still_deletes_branded_full_source(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    downloader = _PreviewDownloader(tmp_path)
    settings = _preview_settings(tmp_path).model_copy(
        update={
            "source_preview_enabled": False,
            "youtube_clean_source_substitution_enabled": True,
            "youtube_same_moment_match_enabled": True,
        }
    )
    service = SourceMediaAnalysisService(settings=settings, downloader=downloader)
    analysis = _analysis(active_point=True)
    assert analysis.visual_assessment is not None
    analysis = analysis.model_copy(
        update={
            "visual_assessment": analysis.visual_assessment.model_copy(
                update={"foreign_watermark_visible": True}
            )
        }
    )

    async def fake_analyze(*_args: object, **_kwargs: object) -> SourceMediaAnalysis:
        return analysis

    async def fail_profile(*_args: object, **_kwargs: object) -> SameMomentProfile:
        raise RuntimeError("local fingerprint failure")

    monkeypatch.setattr(service, "analyze_file", fake_analyze)
    monkeypatch.setattr(service._same_moment_matcher, "build_profile", fail_profile)

    result = await service.analyze_candidates_detailed([_long_source()])
    await service.aclose()

    assert result.accepted == ()
    assert result.rejected[0].match_profile is None
    assert downloader.full_discards == 1
    assert any("Could not retain a local same-moment profile" in log for log in result.logs)


@pytest.mark.asyncio
async def test_same_moment_profile_reuses_dense_watermark_ocr(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    downloader = _PreviewDownloader(tmp_path)
    settings = _preview_settings(tmp_path).model_copy(
        update={
            "youtube_clean_source_substitution_enabled": True,
            "youtube_same_moment_match_enabled": True,
        }
    )
    service = SourceMediaAnalysisService(settings=settings, downloader=downloader)
    source = _long_source()
    source_key = service._same_moment_source_key(source)
    service._same_moment_ocr_context[source_key] = "J SINNER\nT PAUL\nTORONTO"
    expected_profile = SameMomentProfile(
        context_terms=("jannik sinner", "tommy paul"),
        fingerprints=(FrameFingerprint(2, b"\x02", (2, 2, 2)),),
    )
    observed: dict[str, object] = {}

    async def fake_profile(*_args: object, **kwargs: object) -> SameMomentProfile:
        observed.update(kwargs)
        return expected_profile

    monkeypatch.setattr(service._same_moment_matcher, "build_profile", fake_profile)

    profile = await service._build_same_moment_profile(
        tmp_path / "source.mp4",
        source,
        _window_analysis(active_point=True),
    )
    await service.aclose()

    assert profile == expected_profile
    assert observed["ocr_text"] == "J SINNER\nT PAUL\nTORONTO"
    assert source_key not in service._same_moment_ocr_context


@pytest.mark.asyncio
async def test_failed_full_revalidation_deletes_new_full_quality_cache(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    downloader = _PreviewDownloader(tmp_path)
    service = SourceMediaAnalysisService(
        settings=_preview_settings(tmp_path),
        downloader=downloader,
    )

    async def fake_analyze(
        _path,
        _source,
        *,
        preview_mode: bool = False,
        preferred_window: HighlightWindow | None = None,
    ) -> SourceMediaAnalysis:
        return _window_analysis(active_point=preview_mode)

    monkeypatch.setattr(service, "analyze_file", fake_analyze)

    accepted, _logs = await service.analyze_candidates([_long_source()])
    await service.aclose()

    assert accepted == []
    assert downloader.full_downloads == 1
    assert downloader.full_discards == 1
    assert downloader.preview_discards == 1


@pytest.mark.asyncio
async def test_rejected_non_preview_candidate_does_not_remain_cached(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    downloader = _PreviewDownloader(tmp_path)
    settings = _preview_settings(tmp_path).model_copy(
        update={"source_preview_enabled": False}
    )
    service = SourceMediaAnalysisService(settings=settings, downloader=downloader)

    async def fake_analyze(
        _path,
        _source,
        *,
        preview_mode: bool = False,
        preferred_window: HighlightWindow | None = None,
    ) -> SourceMediaAnalysis:
        assert preview_mode is False
        assert preferred_window is None
        return _window_analysis(active_point=False)

    monkeypatch.setattr(service, "analyze_file", fake_analyze)

    accepted, _logs = await service.analyze_candidates([_long_source()])
    await service.aclose()

    assert accepted == []
    assert downloader.full_downloads == 1
    assert downloader.full_discards == 1
    assert downloader.full_approvals == 0


@pytest.mark.asyncio
async def test_deterministic_rejection_is_recorded_in_the_skip_list(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    downloader = _PreviewDownloader(tmp_path)
    settings = _preview_settings(tmp_path)
    service = SourceMediaAnalysisService(settings=settings, downloader=downloader)

    async def fake_analyze(*_args: object, **_kwargs: object) -> SourceMediaAnalysis:
        return _window_analysis(active_point=False)

    monkeypatch.setattr(service, "analyze_file", fake_analyze)

    result = await service.analyze_candidates_detailed([_long_source()])
    await service.aclose()

    assert result.accepted == ()
    assert SourceRejectionCache(settings).is_rejected(_long_source()) is True


@pytest.mark.asyncio
async def test_branded_rejection_stays_out_of_the_skip_list(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """Clean-source substitution needs the branded source again next cycle."""

    downloader = _PreviewDownloader(tmp_path)
    settings = _preview_settings(tmp_path).model_copy(
        update={"source_preview_enabled": False}
    )
    service = SourceMediaAnalysisService(settings=settings, downloader=downloader)
    branded = _window_analysis(active_point=True).model_copy(
        update={"visual_assessment": _visual_assessment(foreign_watermark_visible=True)}
    )

    async def fake_analyze(*_args: object, **_kwargs: object) -> SourceMediaAnalysis:
        return branded

    monkeypatch.setattr(service, "analyze_file", fake_analyze)

    result = await service.analyze_candidates_detailed([_long_source()])
    await service.aclose()

    assert [rejection.reason for rejection in result.rejected] == [
        FOREIGN_WATERMARK_REJECTION_REASON
    ]
    assert SourceRejectionCache(settings).is_rejected(_long_source()) is False


@pytest.mark.asyncio
async def test_full_quality_hard_gate_raise_lands_in_the_skip_list(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """A hard gate verdict is deterministic; the next cycle must not re-download."""

    downloader = _PreviewDownloader(tmp_path)
    settings = _preview_settings(tmp_path).model_copy(
        update={"source_preview_enabled": False}
    )
    service = SourceMediaAnalysisService(settings=settings, downloader=downloader)

    async def fake_analyze(*_args: object, **_kwargs: object) -> SourceMediaAnalysis:
        raise HardMediaRequirementError(
            "source bitrate is too low to preserve detail"
        )

    monkeypatch.setattr(service, "analyze_file", fake_analyze)

    result = await service.analyze_candidates_detailed([_long_source()])
    await service.aclose()

    assert [rejection.reason for rejection in result.rejected] == [
        "source bitrate is too low to preserve detail"
    ]
    assert SourceRejectionCache(settings).rejection_reason(_long_source()) == (
        "source bitrate is too low to preserve detail"
    )


@pytest.mark.asyncio
async def test_preview_hard_gate_raise_stays_out_of_the_skip_list(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """Preview floors judge the extractor's <=360p rendition, not the source.

    A ladder whose only rung under the preview cap is tiny or low-fps fails
    the reduced gate while the full-quality format would pass the real one,
    so a preview raise is not a verdict the skip list may hold for a week.
    """

    downloader = _PreviewDownloader(tmp_path)
    settings = _preview_settings(tmp_path)
    service = SourceMediaAnalysisService(settings=settings, downloader=downloader)

    async def fake_analyze(
        _path,
        _source,
        *,
        preview_mode: bool = False,
        preferred_window: HighlightWindow | None = None,
    ) -> SourceMediaAnalysis:
        assert preview_mode is True
        raise HardMediaRequirementError(
            "source resolution is too low on its short edge"
        )

    monkeypatch.setattr(service, "analyze_file", fake_analyze)

    result = await service.analyze_candidates_detailed([_long_source()])
    await service.aclose()

    assert [rejection.reason for rejection in result.rejected] == [
        "source resolution is too low on its short edge"
    ]
    assert downloader.full_downloads == 0
    assert SourceRejectionCache(settings).is_rejected(_long_source()) is False


@pytest.mark.asyncio
async def test_full_quality_gate_raise_after_passing_preview_is_recorded(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """The bitrate floor only fires on the full file; that verdict must stick."""

    downloader = _PreviewDownloader(tmp_path)
    settings = _preview_settings(tmp_path)
    service = SourceMediaAnalysisService(settings=settings, downloader=downloader)

    async def fake_analyze(
        _path,
        _source,
        *,
        preview_mode: bool = False,
        preferred_window: HighlightWindow | None = None,
    ) -> SourceMediaAnalysis:
        if preview_mode:
            return _window_analysis(active_point=True, start_time=40.0)
        raise HardMediaRequirementError(
            "source bitrate is too low to preserve detail"
        )

    monkeypatch.setattr(service, "analyze_file", fake_analyze)

    result = await service.analyze_candidates_detailed([_long_source()])
    await service.aclose()

    assert [rejection.reason for rejection in result.rejected] == [
        "source bitrate is too low to preserve detail"
    ]
    assert downloader.full_downloads == 1
    assert downloader.full_discards == 1
    assert SourceRejectionCache(settings).rejection_reason(_long_source()) == (
        "source bitrate is too low to preserve detail"
    )


@pytest.mark.asyncio
async def test_genuine_analysis_failure_stays_out_of_the_skip_list(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """A flaky download is transient; the next cycle must retry it."""

    downloader = _PreviewDownloader(tmp_path)
    settings = _preview_settings(tmp_path).model_copy(
        update={"source_preview_enabled": False}
    )
    service = SourceMediaAnalysisService(settings=settings, downloader=downloader)

    async def fake_analyze(*_args: object, **_kwargs: object) -> SourceMediaAnalysis:
        raise RuntimeError("provider closed the connection mid-download")

    monkeypatch.setattr(service, "analyze_file", fake_analyze)

    result = await service.analyze_candidates_detailed([_long_source()])
    await service.aclose()

    assert len(result.rejected) == 1
    assert result.rejected[0].reason.startswith("local analysis failed (RuntimeError")
    assert SourceRejectionCache(settings).is_rejected(_long_source()) is False



@pytest.mark.asyncio
async def test_unavailable_ocr_engine_stops_the_cycle_instead_of_rejecting(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """One missing engine must not become a stream of per-candidate rejections."""

    downloader = _PreviewDownloader(tmp_path)
    settings = _preview_settings(tmp_path).model_copy(
        update={"source_preview_enabled": False}
    )
    service = SourceMediaAnalysisService(settings=settings, downloader=downloader)

    async def fake_analyze(*_args: object, **_kwargs: object) -> SourceMediaAnalysis:
        raise media_analysis_module.OcrEngineUnavailableError("no OCR engine")

    monkeypatch.setattr(service, "analyze_file", fake_analyze)

    with pytest.raises(media_analysis_module.OcrEngineUnavailableError):
        await service.analyze_candidates_detailed([_long_source()])
    await service.aclose()

    assert downloader.full_discards == 1
    assert SourceRejectionCache(settings).is_rejected(_long_source()) is False


def _vision_budget_settings(tmp_path) -> Settings:
    """Reproduce the shipped budget: four analysed candidates, two vision slots."""

    return _preview_settings(tmp_path).model_copy(
        update={
            "source_vision_candidate_limit": 2,
            "source_analysis_candidate_limit": 4,
            "source_analysis_accepted_limit": 2,
        }
    )


def _reserving_analyzer(service, calls: list[tuple[str, bool]]):
    """Mirror analyze_file: charge the vision budget on every analysis pass."""

    async def fake_analyze(
        _path,
        source: SourceVideoAsset,
        *,
        preview_mode: bool = False,
        preferred_window: HighlightWindow | None = None,
    ) -> SourceMediaAnalysis:
        service._reserve_vision_candidate()
        calls.append((source.source_id or "", preview_mode))
        return _window_analysis(active_point=True)

    return fake_analyze


@pytest.mark.asyncio
async def test_preview_and_full_passes_cost_one_vision_candidate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    downloader = _PreviewDownloader(tmp_path)
    service = SourceMediaAnalysisService(
        settings=_vision_budget_settings(tmp_path),
        downloader=downloader,
    )
    calls: list[tuple[str, bool]] = []
    monkeypatch.setattr(service, "analyze_file", _reserving_analyzer(service, calls))

    result = await service.analyze_candidates_detailed([_long_source()])
    await service.aclose()

    assert calls == [("longpreview", True), ("longpreview", False)]
    assert service._vision_candidate_count == 1
    assert len(result.accepted) == 1


@pytest.mark.asyncio
async def test_second_candidate_is_still_analysed_at_the_shipped_vision_limit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    downloader = _PreviewDownloader(tmp_path)
    service = SourceMediaAnalysisService(
        settings=_vision_budget_settings(tmp_path),
        downloader=downloader,
    )
    second = _long_source().model_copy(update={"source_id": "secondpreview"})
    calls: list[tuple[str, bool]] = []
    monkeypatch.setattr(service, "analyze_file", _reserving_analyzer(service, calls))

    result = await service.analyze_candidates_detailed([_long_source(), second])
    await service.aclose()

    assert [source_id for source_id, _preview in calls] == [
        "longpreview",
        "longpreview",
        "secondpreview",
        "secondpreview",
    ]
    assert service._vision_candidate_count == 2
    assert len(result.accepted) == 2
    assert not any("Stopped local analysis" in log for log in result.logs)


@pytest.mark.asyncio
async def test_fallback_search_pool_keeps_its_own_vision_budget(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    downloader = _PreviewDownloader(tmp_path)
    service = SourceMediaAnalysisService(
        settings=_vision_budget_settings(tmp_path),
        downloader=downloader,
    )
    second = _long_source().model_copy(update={"source_id": "secondpreview"})
    fallback = _long_source().model_copy(update={"source_id": "fallbackpreview"})
    calls: list[tuple[str, bool]] = []
    monkeypatch.setattr(service, "analyze_file", _reserving_analyzer(service, calls))

    main = await service.analyze_candidates_detailed(
        [_long_source(), second],
        uncached_vision_limit=1,
    )
    fallback_result = await service.analyze_candidates_detailed(
        [fallback],
        uncached_vision_limit=1,
    )
    await service.aclose()

    # The reserved main pool stops at its own budget instead of draining the
    # global ceiling that the later fallback search still needs.
    assert len(main.accepted) == 1
    assert any("source-pool vision limit" in log for log in main.logs)
    assert len(fallback_result.accepted) == 1
    assert ("fallbackpreview", True) in calls
    assert service._vision_candidate_count == 2


def test_preview_resolution_gate_allows_360p_only_in_preview_mode() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_segment_mining_enabled=True,
        _env_file=None,
    )

    service._validate_hard_media_requirements(
        180,
        640,
        360,
        30,
        preview_mode=True,
    )
    with pytest.raises(ValueError, match="short edge"):
        service._validate_hard_media_requirements(180, 640, 360, 30)


def test_exact_window_rebuild_preserves_timestamps_and_recomputes_signals() -> None:
    preferred = HighlightWindow(40, 76, 90, 1, 2, -30, -20, 0)
    motion = [(float(second), 8.0) for second in range(180)]
    audio = [(float(second), -18.0) for second in range(180)]

    rebuilt = SourceMediaAnalysisService._rebuild_exact_window(
        object.__new__(SourceMediaAnalysisService),
        preferred,
        duration=180,
        motion_samples=motion,
        audio_samples=audio,
    )

    assert (rebuilt.start_time, rebuilt.end_time) == (40, 76)
    assert rebuilt.mean_motion == 8.0
    assert rebuilt.mean_audio_db == -18.0


def test_semantic_gate_rejects_high_quality_non_point_footage() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_analysis_min_score=0,
        _env_file=None,
    )
    assert service._rejection_reason(_analysis(active_point=False)) == (
        "local vision found no active competitive tennis point"
    )


def _gate(**overrides: object) -> SourceMediaAnalysisService:
    service = object.__new__(SourceMediaAnalysisService)
    payload: dict[str, object] = {
        "mock_mode": True,
        "source_analysis_min_score": 0,
        "_env_file": None,
    }
    payload.update(overrides)
    service.settings = Settings(
        **payload,
    )
    return service


def test_the_gate_refuses_a_source_that_cannot_reach_the_render_floor() -> None:
    """A 25s source used to be admitted and then crash the strategist.

    CreativeBrief requires 30s, so the brief raised inside strategy_node, the
    cycle exited non-zero, and the operator was paged every few minutes on
    2026-08-17. An unusable source belongs to this gate, which already owns
    every other floor.
    """

    analysis = _analysis(active_point=True).model_copy(
        update={
            "duration_seconds": 25.0,
            "recommended_start_time": 0.0,
            "recommended_end_time": 25.0,
        }
    )

    assert _gate()._rejection_reason(analysis) == (
        "source cannot supply a 30 second edit"
    )


def test_the_gate_admits_a_short_window_the_source_can_still_widen() -> None:
    """27.05s inside a 60s source is a window to widen, not a source to drop."""

    analysis = _analysis(active_point=True).model_copy(
        update={
            "duration_seconds": 60.0,
            "recommended_start_time": 5.0,
            "recommended_end_time": 32.05,
        }
    )

    assert _gate()._rejection_reason(analysis) is None


def test_short_edit_rescue_admits_a_complete_25_second_source() -> None:
    analysis = _analysis(active_point=True).model_copy(
        update={
            "duration_seconds": 25.0,
            "recommended_start_time": 0.0,
            "recommended_end_time": 25.0,
        }
    )

    assert _gate(
        source_short_edit_rescue_enabled=True,
        min_source_duration_seconds=20,
    )._rejection_reason(analysis) is None


def test_short_edit_rescue_still_refuses_a_source_below_its_floor() -> None:
    analysis = _analysis(active_point=True).model_copy(
        update={
            "duration_seconds": 19.0,
            "recommended_start_time": 0.0,
            "recommended_end_time": 19.0,
        }
    )

    assert _gate(
        source_short_edit_rescue_enabled=True,
        min_source_duration_seconds=20,
    )._rejection_reason(analysis) == "source cannot supply a 20 second edit"


def test_semantic_gate_requires_a_visible_payoff() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_analysis_min_score=0,
        _env_file=None,
    )
    analysis = _analysis(active_point=True)
    assert analysis.visual_assessment is not None
    analysis = analysis.model_copy(
        update={
            "visual_assessment": analysis.visual_assessment.model_copy(
                update={"point_payoff_visible": False}
            )
        }
    )

    assert service._rejection_reason(analysis) == (
        "local vision did not confirm a point conclusion or reaction"
    )


def test_uncached_vision_candidate_limit_is_enforced() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_vision_candidate_limit=2,
        _env_file=None,
    )
    service._vision_candidate_count = 0

    for _candidate in range(2):
        service._vision_reserved_for_candidate = False
        service._reserve_vision_candidate()

    service._vision_reserved_for_candidate = False
    with pytest.raises(VisionCandidateLimitReached):
        service._reserve_vision_candidate()


@pytest.mark.asyncio
async def test_ollama_request_has_an_explicit_async_timeout() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_vision_timeout_seconds=0.01,
        _env_file=None,
    )

    class HangingClient:
        async def post(self, *_args: object, **_kwargs: object) -> httpx.Response:
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

    service._client = HangingClient()

    with pytest.raises(httpx.ReadTimeout, match="local Ollama vision timed out"):
        await service._request_ollama_chat({})


@pytest.mark.asyncio
async def test_ollama_request_retries_schema_server_error_with_json_mode() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_vision_timeout_seconds=0.1,
        _env_file=None,
    )

    class SchemaRejectingClient:
        def __init__(self) -> None:
            self.payloads: list[dict[str, object]] = []

        async def post(self, *_args: object, **kwargs: object) -> httpx.Response:
            request_payload = kwargs["json"]
            assert isinstance(request_payload, dict)
            self.payloads.append(request_payload)
            request = httpx.Request("POST", "http://ollama/api/chat")
            if len(self.payloads) == 1:
                return httpx.Response(500, request=request)
            return httpx.Response(
                200,
                json={"message": {"content": "{}"}},
                request=request,
            )

    client = SchemaRejectingClient()
    service._client = client

    response = await service._request_ollama_chat(
        {"model": "qwen2.5vl:3b", "format": {"type": "object"}}
    )

    assert response.status_code == 200
    assert len(client.payloads) == 2
    assert isinstance(client.payloads[0]["format"], dict)
    assert client.payloads[1]["format"] == "json"


@pytest.mark.asyncio
async def test_structured_vision_requests_share_one_bounded_round_trip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(mock_mode=True, _env_file=None)
    payloads: list[dict[str, object]] = []

    async def fake_chat(payload: dict[str, object]) -> httpx.Response:
        payloads.append(payload)
        return httpx.Response(
            200,
            json={"message": {"content": None}},
            request=httpx.Request("POST", "http://ollama/api/chat"),
        )

    monkeypatch.setattr(service, "_request_ollama_chat", fake_chat)

    with pytest.raises(ValueError, match="Ollama watermark response"):
        await service._request_watermark_confirmation(images=["frame"])
    with pytest.raises(ValueError, match="Ollama framing response"):
        await service._request_framing_confirmation(images=["frame"])

    assert [payload["format"] for payload in payloads] == [
        WatermarkConfirmation.model_json_schema(),
        FramingConfirmation.model_json_schema(),
    ]
    assert [payload["options"]["num_predict"] for payload in payloads] == [120, 300]
    assert all(payload["keep_alive"] == "5m" for payload in payloads)


def test_source_pool_vision_reservation_preserves_global_capacity() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_vision_candidate_limit=3,
        _env_file=None,
    )
    service._vision_candidate_count = 0
    service._vision_pool_start = 0
    service._vision_pool_limit = 2

    for _candidate in range(2):
        service._vision_reserved_for_candidate = False
        service._reserve_vision_candidate()

    service._vision_reserved_for_candidate = False
    with pytest.raises(VisionCandidateLimitReached, match="source-pool"):
        service._reserve_vision_candidate()
    assert service._vision_candidate_count == 2


def test_multi_window_selection_falls_back_from_unsafe_model_choice() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_analysis_min_score=0,
        _env_file=None,
    )
    windows = [
        HighlightWindow(0, 36, 90, 10, 20, -20, -10, 0),
        HighlightWindow(90, 126, 80, 8, 18, -22, -11, 0),
    ]
    selection = HighlightWindowSelection(
        selected_candidate_index=0,
        candidates=[
            WindowVisualAssessment(
                candidate_index=0,
                assessment=_visual_assessment(vertical_fit_score=4),
            ),
            WindowVisualAssessment(
                candidate_index=1,
                assessment=_visual_assessment(vertical_fit_score=8),
            ),
        ],
    )

    selected_window, selected_assessment = service._choose_assessed_highlight_window(
        windows,
        selection,
    )

    assert selected_window == windows[1]
    assert selected_assessment.vertical_fit_score == 8


def test_multi_window_selection_fails_closed_when_every_candidate_is_unsafe() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_analysis_min_score=0,
        _env_file=None,
    )
    windows = [
        HighlightWindow(0, 36, 90, 10, 20, -20, -10, 0),
        HighlightWindow(90, 126, 80, 8, 18, -22, -11, 0),
    ]
    selection = HighlightWindowSelection(
        selected_candidate_index=0,
        candidates=[
            WindowVisualAssessment(
                candidate_index=0,
                assessment=_visual_assessment(vertical_fit_score=4),
            ),
            WindowVisualAssessment(
                candidate_index=1,
                assessment=_visual_assessment(active_point_visible=False),
            ),
        ],
    )

    selected_window, selected_assessment = service._choose_assessed_highlight_window(
        windows,
        selection,
    )

    assert selected_window == windows[0]
    assert service._visual_rejection_reason(selected_assessment) is not None


def test_highlight_selection_requires_unique_complete_candidate_indices() -> None:
    duplicate = WindowVisualAssessment(
        candidate_index=0,
        assessment=_visual_assessment(),
    )
    with pytest.raises(ValueError, match="unique"):
        HighlightWindowSelection(
            selected_candidate_index=0,
            candidates=[duplicate, duplicate],
        )

    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(mock_mode=True, _env_file=None)
    incomplete = HighlightWindowSelection(
        selected_candidate_index=0,
        candidates=[duplicate],
    )
    windows = [
        HighlightWindow(0, 36, 90, 10, 20, -20, -10, 0),
        HighlightWindow(90, 126, 80, 8, 18, -22, -11, 0),
    ]
    with pytest.raises(ValueError, match="every highlight candidate"):
        service._choose_assessed_highlight_window(windows, incomplete)


@pytest.mark.asyncio
async def test_multi_window_assessment_uses_two_contact_sheet_images(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_segment_mining_enabled=True,
        source_vision_enabled=True,
        source_segment_visual_candidate_count=2,
        source_vision_frame_count=8,
        source_cache_dir=tmp_path,
        _env_file=None,
    )
    # OCR is not this test's subject; a CI host may have no OCR engine.
    monkeypatch.setattr(service, "_native_ocr_text", _no_ocr_text)
    windows = [
        HighlightWindow(0, 36, 90, 10, 20, -20, -10, 0),
        HighlightWindow(90, 126, 80, 8, 18, -22, -11, 0),
    ]
    source = SourceVideoAsset(
        platform="youtube_shorts",
        origin_account="wimbledon",
        video_url="https://youtube.com/watch?v=windowcompare",
        source_id="windowcompare",
        duration_seconds=180,
        view_count=500_000,
        comment_count=1_000,
        save_count=0,
        audio_id="windowcompare",
        raw_transcript="Alcaraz and Sinner trade shots at Wimbledon.",
    )
    request_image_counts: list[int] = []
    contact_frame_counts: list[int] = []

    async def fake_extract(
        path: object,
        frame_dir: object,
        start_time: float,
        end_time: float,
        *,
        frame_count: int | None = None,
    ) -> list[object]:
        assert frame_count == 4
        paths = []
        for index in range(frame_count):
            frame_path = frame_dir / f"frame-{index}.jpg"
            frame_path.write_bytes(b"jpeg")
            paths.append(frame_path)
        return paths

    async def fake_contact_sheets(
        frame_paths: list[Path],
        *,
        output_dir: Path,
        prefix: str,
    ) -> list[str]:
        contact_frame_counts.append(len(frame_paths))
        assert output_dir.name.startswith("candidate-")
        assert prefix == "comparison"
        return [f"sheet-{len(contact_frame_counts)}"]

    async def fake_request(
        *,
        prompt: str,
        images: list[str],
    ) -> HighlightWindowSelection:
        assert "candidate_index" in prompt
        request_image_counts.append(len(images))
        return HighlightWindowSelection(
            selected_candidate_index=0,
            candidates=[
                WindowVisualAssessment(
                    candidate_index=0,
                    assessment=_visual_assessment(vertical_fit_score=4),
                ),
                WindowVisualAssessment(
                    candidate_index=1,
                    assessment=_visual_assessment(vertical_fit_score=8),
                ),
            ],
        )

    monkeypatch.setattr(service, "_extract_vision_frames", fake_extract)
    monkeypatch.setattr(service, "_encode_contact_sheets", fake_contact_sheets)
    monkeypatch.setattr(service, "_request_highlight_window_selection", fake_request)

    selected_window, _assessment = (
        await service._assess_highlight_windows_with_local_vision(
            path=tmp_path / "source.mp4",
            source=source,
            windows=windows,
        )
    )

    assert selected_window == windows[1]
    assert request_image_counts == [2]
    assert contact_frame_counts == [4, 4]
    assert list(tmp_path.glob(".vision-compare-*")) == []


@pytest.mark.asyncio
async def test_multi_window_action_denial_gets_one_focused_sheet_reassessment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_segment_mining_enabled=True,
        source_vision_enabled=True,
        source_segment_visual_candidate_count=2,
        source_vision_frame_count=8,
        source_cache_dir=tmp_path,
        _env_file=None,
    )
    # OCR is not this test's subject; a CI host may have no OCR engine.
    monkeypatch.setattr(service, "_native_ocr_text", _no_ocr_text)
    windows = [
        HighlightWindow(99, 135, 90, 10, 20, -20, -10, 1),
        HighlightWindow(200, 236, 80, 8, 18, -22, -11, 1),
    ]
    source = SourceVideoAsset(
        platform="youtube_shorts",
        origin_account="tennistv",
        video_url="https://youtube.com/watch?v=focusedcompare",
        source_id="focusedcompare",
        duration_seconds=300,
        view_count=500_000,
        comment_count=1_000,
        save_count=0,
        audio_id="focusedcompare",
        raw_transcript="Sinner faces Paul in Toronto.",
    )
    focused_calls: list[int] = []

    async def fake_extract(
        path: object,
        frame_dir: Path,
        start_time: float,
        end_time: float,
        *,
        frame_count: int | None = None,
    ) -> list[Path]:
        assert frame_count == 4
        paths = []
        for index in range(4):
            frame_path = frame_dir / f"frame-{index}.jpg"
            frame_path.write_bytes(b"jpeg")
            paths.append(frame_path)
        return paths

    async def fake_contact_sheets(
        frame_paths: list[Path],
        *,
        output_dir: Path,
        prefix: str,
    ) -> list[str]:
        return [f"sheet-{output_dir.name}"]

    async def fake_selection(
        *,
        prompt: str,
        images: list[str],
    ) -> HighlightWindowSelection:
        denied = _visual_assessment(
            active_point_visible=False,
            shot_exchange_visible=False,
            point_payoff_visible=False,
            action_score=1,
            viral_moment_score=1,
            summary="Players are on a tennis court.",
        )
        return HighlightWindowSelection(
            selected_candidate_index=0,
            candidates=[
                WindowVisualAssessment(candidate_index=0, assessment=denied),
                WindowVisualAssessment(candidate_index=1, assessment=denied),
            ],
        )

    async def fake_focused(
        *,
        prompt: str,
        images: list[str],
        schema: dict[str, object],
    ) -> SourceVisualAssessment:
        assert "racket/striking pose" in prompt
        assert images == ["sheet-candidate-0"]
        focused_calls.append(len(images))
        return _visual_assessment()

    monkeypatch.setattr(service, "_extract_vision_frames", fake_extract)
    monkeypatch.setattr(service, "_encode_contact_sheets", fake_contact_sheets)
    monkeypatch.setattr(service, "_request_highlight_window_selection", fake_selection)
    monkeypatch.setattr(service, "_request_visual_assessment", fake_focused)

    selected, assessment = await service._assess_highlight_windows_with_local_vision(
        path=tmp_path / "source.mp4",
        source=source,
        windows=windows,
    )

    assert selected == windows[0]
    assert assessment.active_point_visible is True
    assert assessment.shot_exchange_visible is True
    assert focused_calls == [1]


@pytest.mark.asyncio
async def test_payoff_contact_sheet_centers_on_mined_signal_peak(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(mock_mode=True, _env_file=None)
    window = HighlightWindow(
        99,
        135,
        90,
        10,
        20,
        -20,
        -10,
        1,
        payoff_time=129,
    )
    extracted_ranges: list[tuple[float, float, int | None]] = []

    async def fake_extract(
        path: Path,
        frame_dir: Path,
        start_time: float,
        end_time: float,
        *,
        frame_count: int | None = None,
    ) -> list[Path]:
        extracted_ranges.append((start_time, end_time, frame_count))
        paths = []
        for index in range(4):
            frame_path = frame_dir / f"frame-{index}.jpg"
            frame_path.write_bytes(b"jpeg")
            paths.append(frame_path)
        return paths

    async def fake_contact_sheets(
        frame_paths: list[Path],
        *,
        output_dir: Path,
        prefix: str,
    ) -> list[str]:
        assert len(frame_paths) == 4
        assert output_dir.name == "payoff"
        assert prefix == "payoff"
        return ["focused-payoff-sheet"]

    monkeypatch.setattr(service, "_extract_vision_frames", fake_extract)
    monkeypatch.setattr(service, "_encode_contact_sheets", fake_contact_sheets)

    images = await service._payoff_contact_images(
        path=tmp_path / "source.mp4",
        frame_dir=tmp_path,
        window=window,
    )

    assert images == ["focused-payoff-sheet"]
    assert extracted_ranges == [(125.0, 133.0, 4)]


@pytest.mark.asyncio
async def test_contact_sheet_preserves_four_ordered_frame_panels(tmp_path) -> None:
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        pytest.skip("FFmpeg tools are not installed")
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(mock_mode=True, _env_file=None)
    frame_paths: list[Path] = []
    for index, color in enumerate(("red", "green", "blue", "white")):
        frame_path = tmp_path / f"frame-{index}.jpg"
        await service._run_process(
            [
                service.settings.ffmpeg_bin,
                "-hide_banner",
                "-nostats",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"color=c={color}:s=64x36:d=0.1",
                "-frames:v",
                "1",
                "-y",
                str(frame_path),
            ]
        )
        frame_paths.append(frame_path)

    encoded = await service._encode_contact_sheets(
        frame_paths,
        output_dir=tmp_path,
        prefix="unit-contact",
    )

    assert len(encoded) == 1
    assert base64.b64decode(encoded[0]).startswith(b"\xff\xd8")
    sheet_path = tmp_path / "unit-contact-00.jpg"
    stdout, _stderr = await service._run_process(
        [
            service.settings.ffprobe_bin,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-of",
            "csv=p=0:s=x",
            str(sheet_path),
        ]
    )
    assert stdout.strip() == b"128x72"


@pytest.mark.asyncio
async def test_video_signal_scan_captures_real_scene_cut_timestamp(tmp_path) -> None:
    if shutil.which("ffmpeg") is None:
        pytest.skip("FFmpeg is not installed")
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(mock_mode=True, _env_file=None)
    path = tmp_path / "scene-cut.mp4"
    await service._run_process(
        [
            service.settings.ffmpeg_bin,
            "-hide_banner",
            "-nostats",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=320x180:r=30:d=3",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=320x180:r=30:d=3",
            "-filter_complex",
            "[0:v][1:v]concat=n=2:v=1:a=0[out]",
            "-map",
            "[out]",
            "-pix_fmt",
            "yuv420p",
            "-y",
            str(path),
        ]
    )

    motion, _black, scene_times, _blur = await service._analyze_video_signal(
        path,
        6.0,
    )

    assert motion
    assert any(2.8 <= timestamp <= 3.2 for timestamp in scene_times)


@pytest.mark.asyncio
async def test_bounded_video_signal_scan_reports_absolute_timestamps(tmp_path) -> None:
    if shutil.which("ffmpeg") is None:
        pytest.skip("FFmpeg is not installed")
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(mock_mode=True, _env_file=None)
    path = tmp_path / "bounded-scene-cut.mp4"
    await service._run_process(
        [
            service.settings.ffmpeg_bin,
            "-hide_banner",
            "-nostats",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=320x180:r=30:d=6",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=320x180:r=30:d=6",
            "-filter_complex",
            "[0:v][1:v]concat=n=2:v=1:a=0[out]",
            "-map",
            "[out]",
            "-pix_fmt",
            "yuv420p",
            "-y",
            str(path),
        ]
    )

    motion, _black, scene_times, _blur = await service._analyze_video_signal(
        path,
        12.0,
        scan_window=(4.0, 4.0),
    )

    assert motion
    assert all(3.9 <= timestamp <= 8.1 for timestamp, _value in motion)
    assert any(5.8 <= timestamp <= 6.2 for timestamp in scene_times)


def test_bounded_scan_window_pads_and_clamps_the_preview_window() -> None:
    window = HighlightWindow(
        start_time=1.0,
        end_time=37.0,
        score=1.0,
        mean_motion=8.0,
        peak_motion=20.0,
        mean_audio_db=-18.0,
        peak_audio_db=-10.0,
        scene_change_count=1,
    )

    assert SourceMediaAnalysisService._bounded_scan_window(None, duration=900.0) is None
    assert SourceMediaAnalysisService._bounded_scan_window(
        window,
        duration=900.0,
    ) == (0.0, 39.0)


@pytest.mark.asyncio
async def test_preview_selected_window_bounds_the_full_quality_scan(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    settings = Settings(
        mock_mode=True,
        source_segment_mining_enabled=True,
        source_segment_max_duration_seconds=900,
        source_analysis_cache_enabled=False,
        source_vision_enabled=False,
        source_min_mean_motion=0,
        _env_file=None,
    )
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = settings
    service._analysis_cache = SourceMediaAnalysisCache(settings)
    source = SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account="example_creator_b",
        video_url="https://youtube.com/shorts/bounded-scan",
        source_id="bounded-scan",
        view_count=10,
        comment_count=1,
        save_count=0,
        audio_id="rally",
        raw_transcript="A complete tennis point.",
    )
    commands: list[list[str]] = []

    async def fake_probe(_path: Path) -> dict[str, object]:
        return {
            "duration_seconds": 600.0,
            "width": 1920,
            "height": 1080,
            "fps": 30.0,
            "bitrate_bps": 5_000_000,
            "has_audio": True,
        }

    async def fake_run_process(command: list[str]) -> tuple[bytes, bytes]:
        commands.append(command)
        lines = [
            f"[Parsed_metadata_8 @ 0x0] frame:0 pts:0 pts_time:{offset:.2f}\n"
            "[Parsed_metadata_8 @ 0x0] lavfi.signalstats.YAVG=9.000\n"
            for offset in (0.0, 0.5, 1.0, 1.5, 2.0)
        ]
        return b"", "".join(lines).encode("utf-8")

    monkeypatch.setattr(service, "_probe", fake_probe)
    monkeypatch.setattr(service, "_run_process", fake_run_process)

    preferred = HighlightWindow(
        start_time=300.0,
        end_time=336.0,
        score=1.0,
        mean_motion=8.0,
        peak_motion=20.0,
        mean_audio_db=-18.0,
        peak_audio_db=-10.0,
        scene_change_count=1,
    )
    analysis = await service.analyze_file(
        tmp_path / "source.mp4",
        source,
        preferred_window=preferred,
    )

    assert analysis.recommended_start_time == 300.0
    assert analysis.recommended_end_time == 336.0
    assert len(commands) == 2
    for command in commands:
        assert command[command.index("-ss") + 1] == "298.000"
        assert command[command.index("-t") + 1] == "40.000"
        assert command.index("-ss") < command.index("-i")
        assert command.index("-t") < command.index("-i")


def test_scene_scan_coalesces_duplicate_ffmpeg_cut_events() -> None:
    scene_times = SourceMediaAnalysisService._coalesce_scene_change_times(
        [6.86, 8.46, 10.50, 10.54, 25.22, 29.80, 29.82]
    )

    assert scene_times == [6.86, 8.46, 10.50, 25.22, 29.80]


@pytest.mark.asyncio
async def test_analyze_file_uses_safe_alternate_mined_window(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    settings = Settings(
        mock_mode=True,
        source_segment_mining_enabled=True,
        source_segment_max_duration_seconds=240,
        source_segment_target_duration_seconds=36,
        source_segment_visual_candidate_count=2,
        source_vision_enabled=True,
        source_vision_required=True,
        source_vision_frame_count=8,
        source_analysis_cache_enabled=False,
        source_min_mean_motion=0,
        source_min_short_edge_pixels=240,
        source_min_long_edge_pixels=320,
        _env_file=None,
    )
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = settings
    service._vision_candidate_count = 0
    service._analysis_cache = SourceMediaAnalysisCache(settings)
    source = SourceVideoAsset(
        platform="youtube_shorts",
        origin_account="wimbledon",
        video_url="https://youtube.com/watch?v=alternatewindow",
        source_id="alternatewindow",
        duration_seconds=180,
        view_count=500_000,
        comment_count=1_000,
        save_count=0,
        audio_id="alternatewindow",
        raw_transcript="Two complete Wimbledon points.",
    )
    motion_samples = [
        (
            float(second),
            12.0 if 30 <= second <= 65 else 10.0 if 120 <= second <= 155 else 1.0,
        )
        for second in range(180)
    ]

    async def fake_probe(_path: object) -> dict[str, object]:
        return {
            "duration_seconds": 180.0,
            "width": 1280,
            "height": 720,
            "fps": 30.0,
            "bitrate_bps": 4_000_000,
            "has_audio": True,
        }

    async def fake_video_signal(
        _path: object,
        _duration: float,
        *,
        scan_window: tuple[float, float] | None = None,
    ) -> tuple[
        list[tuple[float, float]],
        list[tuple[float, float]],
        list[float],
        None,
    ]:
        return motion_samples, [], [], None

    async def fake_audio_signal(
        _path: object,
        *,
        scan_window: tuple[float, float] | None = None,
    ) -> tuple[float, list[tuple[float, float]]]:
        return -25.0, [(float(second), -25.0) for second in range(180)]

    async def fake_visual_compare(
        *,
        path: object,
        source: SourceVideoAsset,
        windows: list[HighlightWindow],
    ) -> tuple[HighlightWindow, SourceVisualAssessment]:
        assert len(windows) == 2
        return windows[1], _visual_assessment(vertical_fit_score=8)

    monkeypatch.setattr(service, "_probe", fake_probe)
    monkeypatch.setattr(service, "_analyze_video_signal", fake_video_signal)
    monkeypatch.setattr(service, "_analyze_audio_signal", fake_audio_signal)
    monkeypatch.setattr(
        service,
        "_assess_highlight_windows_with_local_vision",
        fake_visual_compare,
    )

    analysis = await service.analyze_file(tmp_path / "source.mp4", source)

    assert analysis.recommended_start_time == 120
    assert analysis.recommended_end_time == 156
    assert analysis.visual_assessment is not None
    assert analysis.visual_assessment.vertical_fit_score == 8


@pytest.mark.asyncio
async def test_analyze_file_limits_vision_to_top_mined_window(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    settings = Settings(
        mock_mode=True,
        source_segment_mining_enabled=True,
        source_segment_max_duration_seconds=240,
        source_segment_visual_candidate_count=1,
        source_vision_enabled=True,
        source_vision_required=True,
        source_vision_frame_count=4,
        source_analysis_cache_enabled=False,
        source_min_mean_motion=0,
        source_min_short_edge_pixels=240,
        source_min_long_edge_pixels=320,
        _env_file=None,
    )
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = settings
    service._vision_candidate_count = 0
    service._analysis_cache = SourceMediaAnalysisCache(settings)
    source = SourceVideoAsset(
        platform="youtube_shorts",
        origin_account="example_creator_b",
        video_url="https://youtube.com/watch?v=singlewindow",
        source_id="singlewindow",
        duration_seconds=180,
        view_count=500_000,
        comment_count=1_000,
        save_count=0,
        audio_id="singlewindow",
        raw_transcript="A complete tennis point.",
    )
    windows = [
        HighlightWindow(30, 66, 90, 10, 20, -20, -10, 0),
        HighlightWindow(120, 156, 80, 8, 18, -22, -11, 0),
    ]
    vision_calls: list[tuple[float, float]] = []

    async def fake_probe(_path: object) -> dict[str, object]:
        return {
            "duration_seconds": 180.0,
            "width": 1280,
            "height": 720,
            "fps": 30.0,
            "bitrate_bps": 4_000_000,
            "has_audio": True,
        }

    async def fake_video_signal(
        _path: object,
        _duration: float,
        *,
        scan_window: tuple[float, float] | None = None,
    ) -> tuple[list[tuple[float, float]], list[tuple[float, float]], list[float], None]:
        return [(float(second), 10.0) for second in range(180)], [], [], None

    async def fake_audio_signal(
        _path: object,
        *,
        scan_window: tuple[float, float] | None = None,
    ) -> tuple[float, list[tuple[float, float]]]:
        return -25.0, [(float(second), -25.0) for second in range(180)]

    def fake_select_windows(**_kwargs: object) -> list[HighlightWindow]:
        return windows

    def fake_window_gate(*_args: object, **_kwargs: object) -> bool:
        return True

    async def fake_assess(
        *,
        path: object,
        source: SourceVideoAsset,
        start_time: float,
        end_time: float,
        payoff_time: float | None,
    ) -> SourceVisualAssessment:
        del path, source, payoff_time
        vision_calls.append((start_time, end_time))
        return _visual_assessment()

    async def fake_match_context(
        _path: object,
        *,
        start_time: float,
        end_time: float,
    ) -> tuple[list[str], str | None]:
        del start_time, end_time
        return [], None

    monkeypatch.setattr(service, "_probe", fake_probe)
    monkeypatch.setattr(service, "_analyze_video_signal", fake_video_signal)
    monkeypatch.setattr(service, "_analyze_audio_signal", fake_audio_signal)
    monkeypatch.setattr(service, "_select_highlight_windows", fake_select_windows)
    monkeypatch.setattr(service, "_window_passes_deterministic_gates", fake_window_gate)
    monkeypatch.setattr(service, "_assess_with_local_vision", fake_assess)
    monkeypatch.setattr(service, "_extract_visible_match_context", fake_match_context)

    analysis = await service.analyze_file(tmp_path / "source.mp4", source)

    assert vision_calls == [(30, 66)]
    assert analysis.recommended_start_time == 30
    assert analysis.recommended_end_time == 66


@pytest.mark.asyncio
async def test_analyze_file_uses_vision_to_salvage_coherent_high_edit_source(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    settings = Settings(
        mock_mode=True,
        source_vision_enabled=True,
        source_vision_required=True,
        source_max_scene_change_count=5,
        source_analysis_cache_enabled=False,
        source_min_mean_motion=0,
        source_min_short_edge_pixels=240,
        source_min_long_edge_pixels=320,
        _env_file=None,
    )
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = settings
    service._vision_candidate_count = 0
    service._analysis_cache = SourceMediaAnalysisCache(settings)
    source = SourceVideoAsset(
        platform="tiktok",
        origin_account="example_creator_e",
        video_url="https://www.tiktok.com/@example_creator_e/video/123456789",
        source_id="123456789",
        duration_seconds=36,
        view_count=100_000,
        comment_count=100,
        save_count=0,
        audio_id="123456789",
        raw_transcript="A rapid tennis montage.",
    )
    montage_window = HighlightWindow(0, 36, 10, 8, 12, -20, -10, 28)

    async def fake_probe(_path: object) -> dict[str, object]:
        return {
            "duration_seconds": 36.0,
            "width": 1080,
            "height": 1540,
            "fps": 60.0,
            "bitrate_bps": 4_000_000,
            "has_audio": True,
        }

    async def fake_video_signal(
        _path: object,
        _duration: float,
        *,
        scan_window: tuple[float, float] | None = None,
    ) -> tuple[list[tuple[float, float]], list[tuple[float, float]], list[float], None]:
        return [(float(second), 10.0) for second in range(36)], [], [], None

    async def fake_audio_signal(
        _path: object,
        *,
        scan_window: tuple[float, float] | None = None,
    ) -> tuple[float, list[tuple[float, float]]]:
        return -20.0, [(float(second), -20.0) for second in range(36)]

    monkeypatch.setattr(service, "_probe", fake_probe)
    monkeypatch.setattr(service, "_analyze_video_signal", fake_video_signal)
    monkeypatch.setattr(service, "_analyze_audio_signal", fake_audio_signal)
    monkeypatch.setattr(
        service,
        "_select_highlight_windows",
        lambda **_kwargs: [montage_window],
    )
    monkeypatch.setattr(
        service,
        "_window_passes_deterministic_gates",
        lambda *_args, **_kwargs: True,
    )
    monkeypatch.setattr(
        service,
        "_assess_with_local_vision",
        lambda **_kwargs: asyncio.sleep(
            0,
            result=_visual_assessment(coherent_single_moment=True),
        ),
    )

    analysis = await service.analyze_file(tmp_path / "source.mp4", source)

    assert analysis.scene_change_count == 28
    assert analysis.visual_assessment is not None
    assert service._rejection_reason(analysis) is None


def test_sparse_frame_exchange_signal_is_not_the_sole_rejection_reason() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_analysis_min_score=0,
        _env_file=None,
    )
    analysis = _analysis(active_point=True)
    assert analysis.visual_assessment is not None
    analysis = analysis.model_copy(
        update={
            "visual_assessment": analysis.visual_assessment.model_copy(
                update={"shot_exchange_visible": False}
            )
        }
    )

    assert service._rejection_reason(analysis) is None


def test_semantic_gate_rejects_multi_segment_story_edit() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_analysis_min_score=0,
        source_max_scene_change_count=1,
        _env_file=None,
    )
    analysis = _analysis(active_point=True).model_copy(
        update={
            "scene_change_count": 2,
            "visual_assessment": _visual_assessment(
                coherent_single_moment=False,
            ),
        }
    )

    assert service._rejection_reason(analysis) == (
        "local vision did not confirm one coherent moment in the high-edit source"
    )


def test_semantic_gate_salvages_only_premium_high_edit_tennis_story() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_analysis_min_score=0,
        source_max_scene_change_count=5,
        source_vision_high_edit_min_action_score=8,
        source_vision_high_edit_min_viral_score=9,
        _env_file=None,
    )
    analysis = _analysis(active_point=True).model_copy(
        update={
            "scene_change_count": 28,
            "visual_assessment": _visual_assessment(
                coherent_single_moment=False,
                action_score=8,
                viral_moment_score=9,
            ),
        }
    )

    assert service._rejection_reason(analysis) is None


def test_watermark_does_not_bypass_high_edit_story_gate() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_analysis_min_score=0,
        source_max_scene_change_count=5,
        _env_file=None,
    )
    analysis = _analysis(active_point=True).model_copy(
        update={
            "scene_change_count": 28,
            "visual_assessment": _visual_assessment(
                coherent_single_moment=False,
                foreign_watermark_visible=True,
                action_score=7,
                viral_moment_score=8,
            ),
        }
    )

    assert service._rejection_reason(analysis) == (
        "local vision did not confirm one coherent moment in the high-edit source"
    )


def test_default_transition_ceiling_matches_aep_reference_range() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_analysis_min_score=0,
        _env_file=None,
    )
    accepted = _analysis(active_point=True).model_copy(
        update={"scene_change_count": 5}
    )
    rejected = accepted.model_copy(
        update={
            "scene_change_count": 6,
            "visual_assessment": _visual_assessment(
                coherent_single_moment=False,
            ),
        }
    )

    assert service._rejection_reason(accepted) is None
    assert service._rejection_reason(rejected) == (
        "local vision did not confirm one coherent moment in the high-edit source"
    )


def test_high_edit_source_above_salvage_ceiling_fails_even_with_positive_vision() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_analysis_min_score=0,
        source_max_scene_change_count=5,
        source_vision_salvage_max_scene_change_count=32,
        _env_file=None,
    )
    analysis = _analysis(active_point=True).model_copy(
        update={"scene_change_count": 33}
    )

    assert service._rejection_reason(analysis) == (
        "source exceeds the high-edit transition safety ceiling"
    )


def test_vision_timestamps_reserve_the_final_sample_for_payoff() -> None:
    timestamps = SourceMediaAnalysisService._frame_timestamps(0, 41, 8)

    assert len(timestamps) == 8
    assert timestamps[-1] == 40.65
    assert timestamps[-2] < 39


def test_strong_point_without_payoff_requests_focused_confirmation() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(mock_mode=True, _env_file=None)
    assessment = _visual_assessment(point_payoff_visible=False)

    assert service._assessment_needs_payoff_confirmation(assessment)


def test_low_action_score_with_visible_exchange_requests_reassessment() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_vision_min_action_score=6,
        _env_file=None,
    )
    assessment = _visual_assessment(action_score=4)

    assert service._assessment_needs_action_reassessment(assessment)


def test_passing_action_score_does_not_request_reassessment() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_vision_min_action_score=6,
        _env_file=None,
    )

    assert not service._assessment_needs_action_reassessment(
        _visual_assessment(action_score=6)
    )


def test_near_threshold_point_without_payoff_requests_confirmation() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_vision_min_viral_moment_score=6,
        _env_file=None,
    )
    assessment = _visual_assessment(
        point_payoff_visible=False,
        viral_moment_score=5,
    )

    assert service._assessment_needs_payoff_confirmation(assessment)


def test_payoff_confirmation_repairs_only_missing_payoff_flag() -> None:
    assessment = _visual_assessment(point_payoff_visible=False)
    confirmation = PointPayoffConfirmation(
        point_concluded_or_result_visible=False,
        meaningful_reaction_visible=True,
        point_still_in_progress=False,
        evidence_text="The final frame shows the opponent laughing after play stops.",
    )

    updated = SourceMediaAnalysisService._apply_payoff_confirmation(
        assessment,
        confirmation,
    )

    assert updated.point_payoff_visible is True
    assert updated.model_dump(exclude={"point_payoff_visible"}) == assessment.model_dump(
        exclude={"point_payoff_visible"}
    )


def test_payoff_confirmation_reaches_unchanged_complete_moment_threshold() -> None:
    assessment = _visual_assessment(
        point_payoff_visible=False,
        viral_moment_score=5,
    )
    confirmation = PointPayoffConfirmation(
        point_concluded_or_result_visible=True,
        meaningful_reaction_visible=False,
        point_still_in_progress=False,
        evidence_text="The scoreboard changes after the rally.",
    )

    updated = SourceMediaAnalysisService._apply_payoff_confirmation(
        assessment,
        confirmation,
        min_viral_score=6,
    )

    assert updated.point_payoff_visible is True
    assert updated.viral_moment_score == 6


def test_payoff_confirmation_never_upgrades_live_action() -> None:
    assessment = _visual_assessment(point_payoff_visible=False)
    confirmation = PointPayoffConfirmation(
        point_concluded_or_result_visible=False,
        meaningful_reaction_visible=False,
        point_still_in_progress=True,
        evidence_text="The ball remains live in the final frame.",
    )

    assert (
        SourceMediaAnalysisService._apply_payoff_confirmation(
            assessment,
            confirmation,
        )
        == assessment
    )


def test_payoff_confirmation_rejects_contradictory_same_point_state() -> None:
    with pytest.raises(ValueError, match="cannot also be marked in progress"):
        PointPayoffConfirmation(
            point_concluded_or_result_visible=True,
            meaningful_reaction_visible=False,
            point_still_in_progress=True,
            evidence_text="The point concludes but the same point remains live.",
        )


def test_normal_broadcast_graphics_can_receive_focused_confirmation() -> None:
    assessment = _visual_assessment(
        large_obstructive_text=True,
        ranking_or_list_format=True,
        persistent_decorative_text=True,
    )

    assert SourceMediaAnalysisService._assessment_needs_text_confirmation(
        assessment
    )

    confirmation = CreatorTextConfirmation(
        large_creator_text_obstructs_action=False,
        ranking_or_list_visible=False,
        persistent_decorative_creator_text=False,
        only_normal_broadcast_graphics=True,
        evidence_text="Only the scorebug, TennisTV logo, and TORONTO court mark appear.",
    )
    updated = SourceMediaAnalysisService._apply_creator_text_confirmation(
        assessment,
        confirmation,
    )

    assert updated.large_obstructive_text is False
    assert updated.ranking_or_list_format is False
    assert updated.persistent_decorative_text is False


@pytest.mark.parametrize(
    "ocr_text",
    [
        "LOOKING INTO HIS BOX",
        "ANOTHER MESSAGE TO HIS BOX",
        "BRO'S PLANNING SOMETHING",
    ],
)
def test_ocr_caption_gate_detects_representative_creator_captions(
    ocr_text: str,
) -> None:
    assert SourceMediaAnalysisService._ocr_text_has_burned_in_caption(ocr_text)


@pytest.mark.parametrize(
    "ocr_text",
    [
        "BNP PARIBAS OPEN",
        "TENNIS TV\nATP TOUR",
        "ALCARAZ 40\nSINNER 30",
        "EMIRATES FLY BETTER",
    ],
)
def test_ocr_caption_gate_ignores_representative_broadcast_text(
    ocr_text: str,
) -> None:
    assert not SourceMediaAnalysisService._ocr_text_has_burned_in_caption(ocr_text)


def test_native_ocr_caption_cannot_be_cleared_as_broadcast_graphics() -> None:
    assessment = _visual_assessment(persistent_decorative_text=True)
    confirmation = CreatorTextConfirmation(
        large_creator_text_obstructs_action=False,
        ranking_or_list_visible=False,
        persistent_decorative_creator_text=False,
        only_normal_broadcast_graphics=True,
        evidence_text="Only normal broadcast text is visible.",
    )

    updated = SourceMediaAnalysisService._apply_creator_text_confirmation(
        assessment,
        confirmation,
        ocr_caption_visible=True,
    )

    assert updated.persistent_decorative_text is True


def test_creator_overlay_confirmation_remains_fail_closed() -> None:
    assessment = _visual_assessment(large_obstructive_text=True)
    confirmation = CreatorTextConfirmation(
        large_creator_text_obstructs_action=True,
        ranking_or_list_visible=False,
        persistent_decorative_creator_text=False,
        only_normal_broadcast_graphics=False,
        evidence_text="A large creator caption covers the near baseline.",
    )

    assert (
        SourceMediaAnalysisService._apply_creator_text_confirmation(
            assessment,
            confirmation,
        )
        == assessment
    )


def test_creator_text_confirmation_rejects_contradictory_flags() -> None:
    with pytest.raises(ValueError, match="cannot also be creator overlays"):
        CreatorTextConfirmation(
            large_creator_text_obstructs_action=True,
            ranking_or_list_visible=False,
            persistent_decorative_creator_text=False,
            only_normal_broadcast_graphics=True,
            evidence_text="Contradictory classification.",
        )


def test_semantic_gate_rejects_weak_complete_moment_score() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_analysis_min_score=0,
        source_vision_min_viral_moment_score=6,
        _env_file=None,
    )
    analysis = _analysis(active_point=True)
    assert analysis.visual_assessment is not None
    analysis = analysis.model_copy(
        update={
            "visual_assessment": analysis.visual_assessment.model_copy(
                update={"viral_moment_score": 5}
            )
        }
    )

    assert service._rejection_reason(analysis) == (
        "local vision found no strong complete tennis moment"
    )


def test_motion_window_selects_dense_action_cluster() -> None:
    samples = [
        *((float(second), 1.0) for second in range(0, 30)),
        *((float(second), 20.0) for second in range(30, 61)),
        *((float(second), 1.0) for second in range(61, 90)),
    ]
    start, end = SourceMediaAnalysisService._recommended_window(90, samples)

    assert 9 <= start <= 31
    assert end - start == 30


def test_visual_assessment_fails_closed_on_contradiction() -> None:
    assessment = _analysis(active_point=True).visual_assessment
    assert assessment is not None
    contradictory = assessment.model_copy(
        update={"content_type": "talking_head", "multiple_players_visible": False}
    )

    normalized = SourceMediaAnalysisService._normalize_visual_assessment(contradictory)

    assert normalized.content_type == "talking_head"
    assert normalized.active_point_visible is False


def test_inconsistent_action_summary_requests_confirmation() -> None:
    assessment = _analysis(active_point=False).visual_assessment
    assert assessment is not None
    contradictory = assessment.model_copy(
        update={
            "content_type": "talking_head",
            "active_point_visible": False,
            "action_score": 0,
            "summary": "Players are actively competing on the court.",
        }
    )

    assert SourceMediaAnalysisService._assessment_is_internally_inconsistent(
        contradictory
    )


def test_return_attempt_summary_requests_confirmation_of_talking_head_label() -> None:
    assessment = _analysis(active_point=False).visual_assessment
    assert assessment is not None
    contradictory = assessment.model_copy(
        update={
            "content_type": "talking_head",
            "active_point_visible": False,
            "multiple_players_visible": False,
            "action_score": 5,
            "summary": (
                "One player is hitting the ball and the other player is trying "
                "to return it."
            ),
        }
    )

    assert SourceMediaAnalysisService._assessment_is_internally_inconsistent(
        contradictory
    )


def test_back_and_forth_summary_requests_action_confirmation() -> None:
    assessment = _analysis(active_point=False).visual_assessment
    assert assessment is not None
    contradictory = assessment.model_copy(
        update={
            "content_type": "talking_head",
            "active_point_visible": False,
            "action_score": 6,
            "summary": "They continue playing back and forth across the court.",
        }
    )

    assert SourceMediaAnalysisService._assessment_is_internally_inconsistent(
        contradictory
    )


@pytest.mark.parametrize(
    "summary",
    [
        "The player in pink is returning the serve on court.",
        "The players rallied from opposite sides of the tennis court.",
    ],
)
def test_return_and_rally_word_forms_request_action_confirmation(
    summary: str,
) -> None:
    assessment = _analysis(active_point=False).visual_assessment
    assert assessment is not None
    contradictory = assessment.model_copy(
        update={
            "content_type": "talking_head",
            "active_point_visible": False,
            "action_score": 6,
            "summary": summary,
        }
    )

    assert SourceMediaAnalysisService._assessment_is_internally_inconsistent(
        contradictory
    )


def test_consistent_non_action_assessment_needs_no_confirmation() -> None:
    assessment = _analysis(active_point=False).visual_assessment
    assert assessment is not None

    assert not SourceMediaAnalysisService._assessment_is_internally_inconsistent(
        assessment
    )


def test_confirmed_shot_exchange_repairs_only_conflicting_label() -> None:
    assessment = _analysis(active_point=False).visual_assessment
    assert assessment is not None
    confirmation = assessment.model_copy(
        update={
            "content_type": "talking_head",
            "action_score": 4,
            "summary": "Both players are hitting the ball back and forth over the net.",
        }
    )

    reconciled = SourceMediaAnalysisService._reconcile_confirmed_assessment(
        confirmation
    )

    assert reconciled.content_type == "live_match"
    assert reconciled.active_point_visible is True
    assert reconciled.tennis_court_visible is True
    assert reconciled.multiple_players_visible is True
    assert reconciled.shot_exchange_visible is True


def test_second_pass_explicit_rally_reaches_unchanged_action_threshold() -> None:
    confirmation = _visual_assessment(
        action_score=4,
        summary="Both players are hitting the ball back and forth over the net.",
    )

    reconciled = SourceMediaAnalysisService._reconcile_confirmed_assessment(
        confirmation,
        min_action_score=6,
    )

    assert reconciled.action_score == 6


def test_weak_second_pass_action_does_not_receive_threshold_bridge() -> None:
    confirmation = _visual_assessment(
        action_score=2,
        summary="Both players are hitting the ball back and forth over the net.",
    )

    reconciled = SourceMediaAnalysisService._reconcile_confirmed_assessment(
        confirmation,
        min_action_score=6,
    )

    assert reconciled.action_score == 2


def test_confirmation_with_low_action_score_stays_rejected() -> None:
    assessment = _analysis(active_point=False).visual_assessment
    assert assessment is not None
    weak_confirmation = assessment.model_copy(
        update={
            "action_score": 1,
            "summary": "Both players are hitting the ball back and forth over the net.",
        }
    )

    assert (
        SourceMediaAnalysisService._reconcile_confirmed_assessment(weak_confirmation)
        == weak_confirmation
    )


def test_corroborated_panel_motion_repairs_low_action_flags() -> None:
    assessment = _analysis(active_point=False).visual_assessment
    assert assessment is not None
    panel_confirmation = assessment.model_copy(
        update={
            "content_type": "live_match",
            "tennis_court_visible": True,
            "multiple_players_visible": True,
            "action_score": 1,
            "summary": (
                "A tennis match is in progress with players changing court "
                "position and racket/striking pose across at least three panels."
            ),
        }
    )

    reconciled = SourceMediaAnalysisService._reconcile_confirmed_assessment(
        panel_confirmation
    )

    assert reconciled.active_point_visible is True
    assert reconciled.shot_exchange_visible is True


def test_panel_motion_without_court_and_both_sides_stays_rejected() -> None:
    assessment = _analysis(active_point=False).visual_assessment
    assert assessment is not None
    weak_panel_claim = assessment.model_copy(
        update={
            "content_type": "live_match",
            "action_score": 1,
            "summary": (
                "Players changing court position and racket/striking pose "
                "across at least three panels."
            ),
        }
    )

    assert (
        SourceMediaAnalysisService._reconcile_confirmed_assessment(weak_panel_claim)
        == weak_panel_claim
    )


def test_watermark_confirmation_rejects_contradictory_decision() -> None:
    with pytest.raises(ValueError, match="both foreign and broadcast-only"):
        WatermarkConfirmation(
            foreign_social_watermark_visible=True,
            normal_broadcast_branding_only=True,
            evidence_text="ATP Tour",
        )


@pytest.mark.asyncio
async def test_watermark_scan_reuses_compact_contact_sheet(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_vision_enabled=True,
        source_vision_required=True,
        source_cache_dir=tmp_path,
        _env_file=None,
    )
    source = SourceVideoAsset(
        platform=Platform.TIKTOK,
        origin_account="example_creator_e",
        video_url="https://www.tiktok.com/@example_creator_e/video/contact-sheet",
        source_id="contact-sheet",
        view_count=100_000,
        comment_count=1,
        save_count=1,
        audio_id="tennis",
        raw_transcript="Djokovic complete tennis point",
    )
    frame_dir: Path | None = None
    watermark_images: list[list[str]] = []

    async def fake_extract(
        _path: Path,
        output_dir: Path,
        _start_time: float,
        _end_time: float,
        *,
        frame_count: int | None = None,
    ) -> list[Path]:
        nonlocal frame_dir
        frame_dir = output_dir
        paths = []
        for index in range(frame_count or 4):
            path = output_dir / f"frame-{index}.jpg"
            path.write_bytes(b"jpeg")
            paths.append(path)
        return paths

    async def fake_contact_sheets(
        _frame_paths: list[Path],
        *,
        output_dir: Path,
        prefix: str,
    ) -> list[str]:
        assert output_dir == frame_dir
        assert prefix == "assessment"
        return ["compact-contact-sheet"]

    async def fake_visual_assessment(
        *,
        prompt: str,
        images: list[str],
        schema: dict[str, object],
    ) -> SourceVisualAssessment:
        assert images == ["compact-contact-sheet"]
        return _visual_assessment()

    async def fake_watermark_confirmation(
        *,
        images: list[str],
    ) -> WatermarkConfirmation:
        watermark_images.append(images)
        return WatermarkConfirmation(
            foreign_social_watermark_visible=False,
            normal_broadcast_branding_only=True,
        )

    async def fake_ocr_frames(*_args: object) -> list[Path]:
        return []

    async def fake_ocr_text(_frames: list[Path]) -> str:
        return ""

    monkeypatch.setattr(
        media_analysis_module,
        "feedback_requires_watermark_scan",
        lambda _settings: True,
    )
    monkeypatch.setattr(service, "_extract_vision_frames", fake_extract)
    monkeypatch.setattr(service, "_encode_contact_sheets", fake_contact_sheets)
    monkeypatch.setattr(service, "_request_visual_assessment", fake_visual_assessment)
    monkeypatch.setattr(
        service,
        "_request_watermark_confirmation",
        fake_watermark_confirmation,
    )
    monkeypatch.setattr(service, "_extract_watermark_ocr_frames", fake_ocr_frames)
    monkeypatch.setattr(service, "_native_ocr_text", fake_ocr_text)

    assessment = await service._assess_with_local_vision(
        path=tmp_path / "source.mp4",
        source=source,
        start_time=0.0,
        end_time=36.0,
    )

    assert assessment.foreign_watermark_visible is False
    assert watermark_images == [["compact-contact-sheet"]]
    assert frame_dir is not None
    assert not frame_dir.exists()


def test_foreign_watermark_confirmation_requires_evidence() -> None:
    with pytest.raises(ValueError, match="visible evidence"):
        WatermarkConfirmation(
            foreign_social_watermark_visible=True,
            normal_broadcast_branding_only=False,
        )


def test_native_ocr_creator_mark_detection_ignores_broadcast_branding() -> None:
    assert SourceMediaAnalysisService._ocr_text_has_creator_mark(
        "Itaú betway ATP TOUR MADE BY EXAMPLE_CREATOR_D",
        origin_account="example_creator_d",
    )
    assert not SourceMediaAnalysisService._ocr_text_has_creator_mark(
        "Itaú betway ATP TOUR Emirates score 4 5 15 15",
        origin_account="example_creator_d",
    )


def test_native_ocr_detects_source_account_handle() -> None:
    assert SourceMediaAnalysisService._ocr_text_has_creator_mark(
        "@Example_Creator_B",
        origin_account="example_creator_b",
    )


def test_native_ocr_allows_reviewed_official_origin_branding() -> None:
    assert not SourceMediaAnalysisService._ocr_text_has_creator_mark(
        "TennisTV ATP TOUR National Bank Open",
        origin_account="TennisTV",
        allow_origin_branding=True,
    )
    assert SourceMediaAnalysisService._ocr_text_has_creator_mark(
        "TennisTV TikTok @reposter",
        origin_account="TennisTV",
        allow_origin_branding=True,
    )


def test_native_ocr_tolerates_one_character_creator_handle_error() -> None:
    assert SourceMediaAnalysisService._ocr_text_has_creator_mark(
        "BNP PARIBAS\nEXAMPLE CREATQR D\nLACOSTE",
        origin_account="example_creator_d",
    )
    assert not SourceMediaAnalysisService._ocr_text_has_creator_mark(
        "BNP PARIBAS\nLACOSTE\nFEDERER",
        origin_account="example_creator_d",
    )


@pytest.mark.asyncio
async def test_focused_watermark_ocr_uses_dense_full_width_frames(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(mock_mode=True, _env_file=None)
    frame_dir = tmp_path / "frames"
    frame_dir.mkdir()
    commands: list[list[str]] = []

    async def fake_run(command: list[str]) -> tuple[bytes, bytes]:
        commands.append(command)
        for index in range(1, 19):
            (frame_dir / f"watermark-{index:02d}.jpg").write_bytes(b"frame")
        return b"", b""

    monkeypatch.setattr(service, "_run_process", fake_run)

    frames = await service._extract_watermark_ocr_frames(
        tmp_path / "source.mp4",
        frame_dir,
        5.0,
        41.0,
    )

    assert len(frames) == 18
    assert commands[0][commands[0].index("-y") + 1] == "-ss"
    assert commands[0][commands[0].index("-loglevel") + 1] == "error"
    assert commands[0][commands[0].index("-frames:v") + 1] == "18"
    filter_value = commands[0][commands[0].index("-vf") + 1]
    assert "fps=0.50000000" in filter_value
    assert "scale=1080:-2" in filter_value


@pytest.mark.asyncio
async def test_local_vision_frame_extraction_is_non_interactive(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(mock_mode=True, source_vision_frame_count=8, _env_file=None)
    frame_dir = tmp_path / "frames"
    frame_dir.mkdir()
    commands: list[list[str]] = []

    async def fake_run(command: list[str]) -> tuple[bytes, bytes]:
        commands.append(command)
        output_path = Path(command[-1])
        if output_path.name == "frame-%02d.jpg":
            for index in range(1, 8):
                (frame_dir / f"frame-{index:02d}.jpg").write_bytes(b"frame")
        else:
            output_path.write_bytes(b"frame")
        return b"", b""

    monkeypatch.setattr(service, "_run_process", fake_run)

    frames = await service._extract_vision_frames(
        tmp_path / "source.mp4",
        frame_dir,
        5.0,
        41.0,
    )

    assert len(frames) == 8
    assert len(commands) == 2
    assert all(command[command.index("-y") + 1] == "-ss" for command in commands)
    assert all(command[command.index("-loglevel") + 1] == "error" for command in commands)
    vision_filters = [command[command.index("-vf") + 1] for command in commands]
    assert all("scale=480:-2" in filter_value for filter_value in vision_filters)


def test_framing_confirmation_rejects_contradictory_safe_decision() -> None:
    with pytest.raises(ValueError, match="complete natural context"):
        FramingConfirmation(
            natural_proportions=True,
            safe_with_contain_letterboxing=True,
            tight_crop_zoom_or_distortion=True,
            evidence_text="The source is visibly zoomed.",
        )


def test_borderline_natural_framing_can_be_confirmed_for_contain_render() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_vision_min_vertical_fit_score=7,
        _env_file=None,
    )
    borderline = _visual_assessment(vertical_fit_score=6)
    confirmation = FramingConfirmation(
        natural_proportions=True,
        safe_with_contain_letterboxing=True,
        tight_crop_zoom_or_distortion=False,
        evidence_text="Both baselines remain visible with natural proportions.",
    )

    assert service._assessment_needs_framing_confirmation(borderline)
    confirmed = service._apply_framing_confirmation(borderline, confirmation)

    assert confirmed.vertical_fit_score == 7


def test_framing_confirmation_cannot_override_strong_crop_rejection() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_vision_min_vertical_fit_score=7,
        _env_file=None,
    )
    rejected = _visual_assessment(vertical_fit_score=5)
    confirmation = FramingConfirmation(
        natural_proportions=True,
        safe_with_contain_letterboxing=True,
        tight_crop_zoom_or_distortion=False,
        evidence_text="Both sides appear visible.",
    )

    assert not service._assessment_needs_framing_confirmation(rejected)
    assert service._apply_framing_confirmation(rejected, confirmation) == rejected




def test_semantic_gate_rejects_preedited_ranking_graphics() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(mock_mode=True, source_analysis_min_score=0, _env_file=None)
    analysis = _analysis(active_point=True)
    assert analysis.visual_assessment is not None
    analysis = analysis.model_copy(
        update={
            "visual_assessment": analysis.visual_assessment.model_copy(
                update={"ranking_or_list_format": True}
            )
        }
    )

    assert service._rejection_reason(analysis) == (
        "local vision found a pre-edited ranking or list format"
    )


def test_preedited_policy_clears_the_ranking_flag_when_accepted() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        reject_preedited_source_formats=False,
        _env_file=None,
    )
    assessment = _visual_assessment(ranking_or_list_format=True)

    cleared = service._apply_preedited_format_policy(assessment)

    assert cleared.ranking_or_list_format is False
    # Only the ranking/list signal is cleared; every other gate still applies.
    branded = service._apply_preedited_format_policy(
        _visual_assessment(
            ranking_or_list_format=True,
            large_obstructive_text=True,
            persistent_decorative_text=True,
            foreign_watermark_visible=True,
        )
    )
    assert branded.large_obstructive_text is True
    assert branded.persistent_decorative_text is True
    assert branded.foreign_watermark_visible is True


def test_preedited_policy_keeps_the_ranking_flag_when_rejected() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        reject_preedited_source_formats=True,
        _env_file=None,
    )
    assessment = _visual_assessment(ranking_or_list_format=True)

    assert service._apply_preedited_format_policy(assessment) == assessment


def test_semantic_gate_accepts_preedited_ranking_when_configured() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_analysis_min_score=0,
        reject_preedited_source_formats=False,
        _env_file=None,
    )
    analysis = _analysis(active_point=True)
    assert analysis.visual_assessment is not None
    accepted = service._apply_preedited_format_policy(
        analysis.visual_assessment.model_copy(
            update={"ranking_or_list_format": True}
        )
    )
    analysis = analysis.model_copy(update={"visual_assessment": accepted})

    assert service._rejection_reason(analysis) is None


def test_semantic_gate_rejects_unsafe_vertical_framing() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(mock_mode=True, source_analysis_min_score=0, _env_file=None)
    analysis = _analysis(active_point=True)
    assert analysis.visual_assessment is not None
    analysis = analysis.model_copy(
        update={
            "visual_assessment": analysis.visual_assessment.model_copy(
                update={"vertical_fit_score": 4}
            )
        }
    )

    assert service._rejection_reason(analysis) == (
        "local vision found unsafe zoomed or distorted vertical framing"
    )


def test_contain_framing_boundary_accepts_six_and_rejects_five() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_analysis_min_score=0,
        source_vision_min_vertical_fit_score=6,
        _env_file=None,
    )
    accepted = _analysis(active_point=True)
    assert accepted.visual_assessment is not None
    accepted = accepted.model_copy(
        update={
            "visual_assessment": accepted.visual_assessment.model_copy(
                update={"vertical_fit_score": 6}
            )
        }
    )
    rejected = accepted.model_copy(
        update={
            "visual_assessment": accepted.visual_assessment.model_copy(
                update={"vertical_fit_score": 5}
            )
        }
    )

    assert service._rejection_reason(accepted) is None
    assert service._rejection_reason(rejected) == (
        "local vision found unsafe zoomed or distorted vertical framing"
    )


def test_media_gate_rejects_ambiguous_three_by_four_social_crop() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_reject_ambiguous_aspect_ratios=True,
        _env_file=None,
    )

    with pytest.raises(ValueError, match="pre-cropped aspect ratio"):
        service._validate_hard_media_requirements(37, 2160, 2880, 30)


def test_media_gate_contains_high_resolution_four_by_five_by_default() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(mock_mode=True, _env_file=None)

    service._validate_hard_media_requirements(37, 1440, 1800, 60)


def test_media_gate_allows_only_bounded_duration_rounding() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(mock_mode=True, _env_file=None)

    service._validate_hard_media_requirements(29.91, 1440, 1800, 60)
    with pytest.raises(ValueError, match="duration"):
        service._validate_hard_media_requirements(29.89, 1440, 1800, 60)


def test_media_gate_accepts_long_source_only_when_mining_is_enabled() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(mock_mode=True, _env_file=None)

    with pytest.raises(ValueError, match="duration"):
        service._validate_hard_media_requirements(360, 1920, 1080, 30)

    service.settings = Settings(
        mock_mode=True,
        source_segment_mining_enabled=True,
        source_segment_max_duration_seconds=720,
        _env_file=None,
    )
    service._validate_hard_media_requirements(360, 1920, 1080, 30)


def test_media_gate_rejects_source_below_the_bitrate_floor() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_min_video_bitrate_bps=600_000,
        _env_file=None,
    )

    # Observed worst tier of the TikTok source pool: a 399 kbps re-encode that
    # clears every pixel and frame-rate gate but carries no recoverable detail.
    with pytest.raises(ValueError, match="bitrate"):
        service._validate_hard_media_requirements(
            37, 1440, 1800, 60, bitrate_bps=399_000
        )

    service._validate_hard_media_requirements(37, 1440, 1800, 60, bitrate_bps=600_000)


def test_media_gate_skips_the_bitrate_floor_when_it_cannot_be_measured() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_min_video_bitrate_bps=600_000,
        _env_file=None,
    )

    # ffprobe reports 0 when neither the stream nor the container advertises a
    # bitrate; refusing those would drop otherwise-valid sources.
    service._validate_hard_media_requirements(37, 1440, 1800, 60, bitrate_bps=0)
    service._validate_hard_media_requirements(37, 1440, 1800, 60, bitrate_bps=None)


def test_media_gate_rejects_sources_the_composition_would_enlarge() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    # The deployed long-edge floor is 880, which is what lets the 720x900 tier
    # through to the upscale check in the first place.
    service.settings = Settings(
        mock_mode=True, source_min_long_edge_pixels=880, _env_file=None
    )

    # The 720x900 tier that produced the worst upload: the 1080x1920 contain fit
    # has to enlarge it 1.5x, so the render ships blown-up 356 kbps footage.
    with pytest.raises(ValueError, match="enlarge"):
        service._validate_hard_media_requirements(37, 720, 900, 30)

    # Native and downscaled sources are untouched.
    service._validate_hard_media_requirements(37, 1080, 1440, 60)
    service._validate_hard_media_requirements(37, 1440, 1080, 60)


def test_media_gate_admits_rescuable_sources_when_upscaling_is_enabled() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    base = dict(mock_mode=True, source_min_long_edge_pixels=880, _env_file=None)

    # Without the rescue the 720x900 tier is rejected outright...
    service.settings = Settings(**base)
    with pytest.raises(ValueError, match="enlarge"):
        service._validate_hard_media_requirements(37, 720, 900, 30)

    # ...and with it the gate judges the dimensions the renderer will actually
    # feed the composition, which are 1080 wide and so never enlarged.
    service.settings = Settings(**base, source_upscale_rescue_enabled=True)
    service._validate_hard_media_requirements(37, 720, 900, 30)


def test_rescue_does_not_excuse_a_source_from_the_other_floors() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    base = dict(
        mock_mode=True,
        source_min_long_edge_pixels=880,
        source_upscale_rescue_enabled=True,
        _env_file=None,
    )

    # Upscaling a starved source only produces a bigger starved source, so the
    # bitrate floor still applies to the source of the worst upload.
    service.settings = Settings(**base, source_min_video_bitrate_bps=600_000)
    with pytest.raises(ValueError, match="bitrate"):
        service._validate_hard_media_requirements(
            37, 720, 900, 30, bitrate_bps=356_279
        )

    # The pixel floors are what decide whether a source is worth rescuing at
    # all; the rescue must not reach below them.
    service.settings = Settings(**base)
    with pytest.raises(ValueError, match="short edge"):
        service._validate_hard_media_requirements(37, 320, 400, 30)


def test_media_gate_upscale_ceiling_is_configurable_and_disablable() -> None:
    service = object.__new__(SourceMediaAnalysisService)

    service.settings = Settings(
        mock_mode=True,
        source_min_long_edge_pixels=880,
        source_max_upscale_factor=1.5,
        _env_file=None,
    )
    service._validate_hard_media_requirements(37, 720, 900, 30)

    service.settings = Settings(
        mock_mode=True,
        source_min_long_edge_pixels=880,
        source_max_upscale_factor=0,
        _env_file=None,
    )
    service._validate_hard_media_requirements(37, 720, 900, 30)


def test_media_gate_exempts_previews_from_the_bitrate_floor() -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_min_video_bitrate_bps=600_000,
        _env_file=None,
    )

    # Previews are deliberately fetched at 360p, so they sit far below the floor
    # the full-quality source has to clear.
    service._validate_hard_media_requirements(
        37, 360, 450, 30, bitrate_bps=120_000, preview_mode=True
    )


def test_window_black_ratio_ignores_black_intro_outside_selected_segment() -> None:
    ratio = SourceMediaAnalysisService._black_ratio_for_window(
        [(0.0, 20.0), (100.0, 101.0)],
        start_time=90.0,
        end_time=126.0,
    )

    assert ratio == pytest.approx(1 / 36)


def test_black_intervals_are_parsed_at_their_reported_offsets() -> None:
    output = (
        "[blackdetect @ 0x0] black_start:1.5 black_end:3.0 black_duration:1.5\n"
    )

    assert SourceMediaAnalysisService._parse_black_intervals(
        output,
        duration=300.0,
        offset=60.0,
    ) == [(61.5, 63.0)]


def test_duration_only_black_report_fails_every_mined_window_closed() -> None:
    # A build that reports black_duration without black_start/black_end cannot
    # locate its black frames, so no window may pass the black-frame gate.
    intervals = SourceMediaAnalysisService._parse_black_intervals(
        "[blackdetect @ 0x0] black_duration:4\n",
        duration=300.0,
    )

    assert SourceMediaAnalysisService._black_ratio_for_window(
        intervals,
        start_time=60.0,
        end_time=95.0,
    ) == pytest.approx(1.0)


def test_audio_samples_are_parsed_with_timestamps() -> None:
    output = """
frame:0 pts:0 pts_time:0
lavfi.astats.Overall.RMS_level=-32.5
frame:1 pts:16000 pts_time:1
lavfi.astats.Overall.RMS_level=-12.25
lavfi.astats.Overall.RMS_level=-inf
"""

    assert SourceMediaAnalysisService._parse_audio_samples(output) == [
        (0.0, -32.5),
        (1.0, -12.25),
    ]


def test_scene_detection_uses_only_the_recommended_render_window() -> None:
    samples = [
        (5.0, 60.0),
        (15.0, 55.0),
        (35.0, 3.0),
        (45.0, 4.0),
        (55.0, 5.0),
    ]

    values = SourceMediaAnalysisService._motion_values_for_window(
        samples,
        start_time=30.0,
        end_time=60.0,
    )

    assert values == [3.0, 4.0, 5.0]


@pytest.mark.parametrize("width,height", [(1080, 1920), (1920, 1080)])
def test_media_gate_accepts_standard_vertical_and_landscape_framing(
    width: int,
    height: int,
) -> None:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(mock_mode=True, _env_file=None)

    service._validate_hard_media_requirements(37, width, height, 30)


def _benchmark_asset(index: int, active_point: bool) -> SourceVideoAsset:
    return SourceVideoAsset(
        platform="tiktok",
        origin_account="review_account",
        video_url=f"https://cdn.example/v{index}",
        source_id=f"vid-{index}",
        view_count=50_000,
        comment_count=10,
        save_count=5,
        audio_id="audio",
        raw_transcript="alcaraz match point winner",
        duration_seconds=36,
        source_width=1080,
        source_height=1920,
        media_analysis=_analysis(active_point=active_point),
        published_at=None,
    )


def _benchmark_case(index: int, active_point: bool, label: ReviewDecision) -> BenchmarkCase:
    asset = _benchmark_asset(index, active_point)
    return BenchmarkCase(label=label, asset=asset, case_id=f"case-{index}")


def test_vision_gate_and_calibration_agree_with_human_labels() -> None:
    settings = Settings(
        mock_mode=True,
        source_analysis_min_score=55,
        source_vision_enabled=True,
        source_vision_required=True,
        min_source_action_score=0,
        min_source_view_count=0,
        min_source_weighted_engagement_rate=0,
        reject_preedited_source_formats=False,
        # The benchmark captions are inherited tennis ones; this test is about
        # the vision gate, not the GTA 6 caption gate.
        source_require_gta6_mention=False,
        _env_file=None,
    )
    cases = [
        *(
            _benchmark_case(index, True, ReviewDecision.APPROVED)
            for index in range(10)
        ),
        *(
            _benchmark_case(100 + index, False, ReviewDecision.REJECTED)
            for index in range(10)
        ),
    ]

    report = evaluate_source_gate(cases, settings=settings)
    assert report.precision == 1.0
    assert report.recall == 1.0
    assert not report.false_accepts
    assert not report.false_rejects

    recommendation = recommend_min_quality_score(cases, min_samples=10)
    assert recommendation.meets_target is True
    assert recommendation.recommended_threshold is not None


def test_a_source_shorter_than_the_mining_target_is_not_mined(monkeypatch) -> None:
    """Mining picks a window out of a LONG source; a short clip has none to pick.

    The miner only emits windows of exactly the target length, so a source
    shorter than that target yields nothing and analysis died with "highlight
    miner found no scorable source window". That rejected perfectly good 22-31s
    clips which are already the right length to publish whole - and those are
    most of what the configured creators post.
    """

    from config import Settings
    from services.media_analysis import SourceMediaAnalysisService

    settings = Settings(
        mock_mode=True,
        source_segment_mining_enabled=True,
        source_segment_target_duration_seconds=30.0,
        _env_file=None,
    )
    service = SourceMediaAnalysisService(settings=settings)
    samples = [(t / 2, 0.5) for t in range(50)]

    short = service._select_highlight_windows(
        duration=24.0, motion_samples=samples, audio_samples=[]
    )

    assert len(short) == 1
    assert short[0].start_time == 0.0
    assert short[0].end_time <= 24.0

    # A source long enough to mine still goes through the miner.
    long_samples = [(t / 2, 0.5) for t in range(240)]
    mined = service._select_highlight_windows(
        duration=120.0, motion_samples=long_samples, audio_samples=[]
    )
    assert mined
    assert mined[0].end_time - mined[0].start_time == pytest.approx(30.0, abs=1.0)


def test_ocr_noise_does_not_invent_a_player_name() -> None:
    """A fabricated name is far worse than a missed one.

    On 2026-08-12 a Kyrgios vs Cilic clip was captioned "Zverev at his best"
    and tagged #Zverev, because the OCR token "sine" matched Sinner: four
    characters against a six-character surname, landing exactly on the 0.80
    ratio bar. The name went straight into the title, caption and hashtags, so
    the pipeline was one approval away from publicly mislabelling an athlete.
    """

    players, _event = SourceMediaAnalysisService._parse_ocr_match_context(
        "sine  Quor  RADO  webuyanycar.com  ATP WORLD TOUR"
    )

    assert players == []


def test_a_surname_cut_by_the_frame_edge_is_still_read() -> None:
    """Truncation is the normal failure and must keep working.

    "RGIOS" is Kyrgios with the start cropped away, and "JOF OVIC" is Djokovic
    corrupted mid-word. Both are far closer to their name than noise is.
    """

    players, _event = SourceMediaAnalysisService._parse_ocr_match_context(
        "RGIOS\nJOF OVIC"
    )

    assert players == ["Djokovic", "Kyrgios"]


def test_hard_media_gate_raises_its_dedicated_rejection_type() -> None:
    """The bitrate floor is a judgment about the source, not a failure.

    It used to raise a bare ValueError, which the candidate loop collapsed
    into "local analysis failed (ValueError)" - the same reason a genuine
    fault produced. The dedicated type keeps it a ValueError for existing
    callers while letting the loop record the gate's own message.
    """

    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_segment_mining_enabled=True,
        source_min_video_bitrate_bps=1_800_000,
        _env_file=None,
    )

    with pytest.raises(HardMediaRequirementError, match="bitrate is too low"):
        service._validate_hard_media_requirements(
            180,
            1080,
            1920,
            60,
            bitrate_bps=900_000,
        )
    assert issubclass(HardMediaRequirementError, ValueError)


@pytest.mark.asyncio
async def test_hard_gate_rejection_records_the_gates_own_reason(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """A quality-gate rejection must be readable without re-running analysis.

    Until 2026-09-01 the reasons ledger showed "local analysis failed
    (ValueError)" for every source the bitrate floor rejected, which is
    indistinguishable from a real fault until someone reproduces the run.
    """

    downloader = _PreviewDownloader(tmp_path)
    settings = _preview_settings(tmp_path).model_copy(
        update={"source_preview_enabled": False}
    )
    service = SourceMediaAnalysisService(settings=settings, downloader=downloader)

    async def gate_reject(*_args: object, **_kwargs: object) -> SourceMediaAnalysis:
        raise HardMediaRequirementError(
            "source bitrate is too low to preserve detail"
        )

    monkeypatch.setattr(service, "analyze_file", gate_reject)

    result = await service.analyze_candidates_detailed([_long_source()])
    await service.aclose()

    assert result.accepted == ()
    assert result.rejected[0].reason == (
        "source bitrate is too low to preserve detail"
    )
    assert any(
        "Rejected source longpreview: source bitrate is too low to preserve "
        "detail." in log
        for log in result.logs
    )


@pytest.mark.asyncio
async def test_analysis_failure_reason_names_class_and_sanitized_message(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """A genuine failure names its cause, with credentials and queries gone.

    "local analysis failed (RuntimeError)" forced a manual reproduction to
    learn that yt-dlp had hiccuped. The message carries the answer, but it can
    embed the source URL and whatever tokens a provider stuffed into it, so it
    goes through the same redaction reviewer feedback does.
    """

    downloader = _PreviewDownloader(tmp_path)
    settings = _preview_settings(tmp_path).model_copy(
        update={"source_preview_enabled": False}
    )
    service = SourceMediaAnalysisService(settings=settings, downloader=downloader)

    async def flaky_download(*_args: object, **_kwargs: object) -> SourceMediaAnalysis:
        raise RuntimeError(
            "Unable to extract universal data for rehydration from "
            "https://www.tiktok.com/@example_creator_m/video/7301?checksum=abc123 "
            "with token sk-proj-FAKEFAKEFAKE1234"
        )

    monkeypatch.setattr(service, "analyze_file", flaky_download)

    result = await service.analyze_candidates_detailed([_long_source()])
    await service.aclose()

    assert result.accepted == ()
    reason = result.rejected[0].reason
    assert reason.startswith("local analysis failed (RuntimeError: ")
    assert "Unable to extract universal data for rehydration" in reason
    assert "checksum" not in reason
    assert "sk-proj" not in reason
    assert "[redacted-token]" in reason
    assert any(
        "Rejected source longpreview: local analysis failed (RuntimeError:"
        in log
        for log in result.logs
    )


@pytest.mark.asyncio
async def test_feedback_watermark_rejection_still_logs_the_analysis_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """A vision timeout on a feedback-flagged source must not read as a verdict.

    On 2026-10-15 vision ReadTimeouts on the VM were all logged as "local
    vision found a foreign social watermark". The rejection and its exact
    reason stay, because clean-source substitution keys on it; the real
    failure is logged beside it.
    """

    downloader = _PreviewDownloader(tmp_path)
    settings = _preview_settings(tmp_path).model_copy(
        update={"source_preview_enabled": False}
    )
    service = SourceMediaAnalysisService(settings=settings, downloader=downloader)
    service._feedback_watermarked_accounts = frozenset({"wimbledon"})

    async def vision_timeout(*_args: object, **_kwargs: object) -> SourceMediaAnalysis:
        raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(service, "analyze_file", vision_timeout)

    result = await service.analyze_candidates_detailed([_long_source()])
    await service.aclose()

    assert result.accepted == ()
    assert len(result.rejected) == 1
    assert result.rejected[0].reason == FOREIGN_WATERMARK_REJECTION_REASON
    assert any(
        "Local analysis of longpreview did not complete" in log
        and "local analysis failed (ReadTimeout: timed out)" in log
        for log in result.logs
    )
    assert any(
        f"Rejected source longpreview: {FOREIGN_WATERMARK_REJECTION_REASON}."
        in log
        for log in result.logs
    )


async def _run_cycle(
    settings: Settings,
    tmp_path,
    analyze_file,
    monkeypatch: pytest.MonkeyPatch,
    *,
    flagged_accounts: frozenset[str] = frozenset({"wimbledon"}),
):
    downloader = _PreviewDownloader(tmp_path)
    service = SourceMediaAnalysisService(settings=settings, downloader=downloader)
    service._feedback_watermarked_accounts = flagged_accounts
    monkeypatch.setattr(service, "analyze_file", analyze_file)
    result = await service.analyze_candidates_detailed([_long_source()])
    await service.aclose()
    return result, downloader


@pytest.mark.asyncio
async def test_repeatedly_failing_flagged_source_stops_taking_the_vision_slot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """A source whose analysis always raises must not be re-analysed every cycle.

    From 2026-10-16 the VM spent the backup pool's single vision slot on one
    reviewer-flagged source for 35 cycles running: the model said watermark
    without evidence, WatermarkConfirmation raised, and nothing was cached.
    After two consecutive failures the source is deferred. It is still
    rejected with the exact watermark reason, and no negative verdict is
    persisted, so clean-source substitution keeps seeing it.
    """

    settings = _preview_settings(tmp_path).model_copy(
        update={"source_preview_enabled": False}
    )
    calls = 0

    async def evidence_missing(*_args: object, **_kwargs: object) -> SourceMediaAnalysis:
        nonlocal calls
        calls += 1
        raise ValueError("foreign watermark decisions require visible evidence")

    for _cycle in range(2):
        result, _downloader = await _run_cycle(
            settings, tmp_path, evidence_missing, monkeypatch
        )
        assert result.rejected[0].reason == FOREIGN_WATERMARK_REJECTION_REASON
    assert calls == 2

    result, downloader = await _run_cycle(
        settings, tmp_path, evidence_missing, monkeypatch
    )

    assert calls == 2
    assert downloader.full_downloads == 0
    assert downloader.preview_downloads == 0
    assert result.accepted == ()
    assert [rejection.reason for rejection in result.rejected] == [
        FOREIGN_WATERMARK_REJECTION_REASON
    ]
    assert any(
        "Deferred local analysis of longpreview until" in log
        and "after 2 consecutive failures" in log
        for log in result.logs
    )
    assert SourceRejectionCache(settings).rejection_reason(_long_source()) is None


@pytest.mark.asyncio
async def test_repeatedly_failing_unflagged_source_is_deferred_not_accepted(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    settings = _preview_settings(tmp_path).model_copy(
        update={"source_preview_enabled": False}
    )
    calls = 0

    async def broken_answer(*_args: object, **_kwargs: object) -> SourceMediaAnalysis:
        nonlocal calls
        calls += 1
        raise ValueError("malformed vision answer")

    for _cycle in range(3):
        result, _downloader = await _run_cycle(
            settings,
            tmp_path,
            broken_answer,
            monkeypatch,
            flagged_accounts=frozenset(),
        )

    assert calls == 2
    assert result.accepted == ()
    assert [rejection.reason for rejection in result.rejected] == [
        "local analysis failed on 2 consecutive attempts"
    ]


@pytest.mark.asyncio
async def test_preview_hard_gate_on_unflagged_source_does_not_start_a_backoff(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """The preview rendition may not condemn a source, so it never defers one."""

    settings = _preview_settings(tmp_path).model_copy(
        update={"source_preview_enabled": False}
    )
    calls = 0

    async def low_bitrate(*_args: object, **_kwargs: object) -> SourceMediaAnalysis:
        nonlocal calls
        calls += 1
        raise HardMediaRequirementError("source bitrate is too low to preserve detail")

    for _cycle in range(3):
        await _run_cycle(
            settings,
            tmp_path,
            low_bitrate,
            monkeypatch,
            flagged_accounts=frozenset(),
        )

    assert SourceAnalysisFailureBackoff(settings).deferral(_long_source()) is None


def test_analysis_failure_backoff_doubles_then_clears(tmp_path) -> None:
    settings = _preview_settings(tmp_path)
    now = 1_000_000.0
    backoff = SourceAnalysisFailureBackoff(settings, clock=lambda: now)
    source = _long_source()

    backoff.record_failure(source)
    assert backoff.deferral(source) is None
    backoff.record_failure(source)
    assert backoff.deferral(source) == (2, now + 2 * 60 * 60)

    now += 2 * 60 * 60
    assert backoff.deferral(source) is None
    backoff.record_failure(source)
    assert backoff.deferral(source) == (3, now + 4 * 60 * 60)

    for _ in range(10):
        backoff.record_failure(source)
    assert backoff.deferral(source) == (13, now + 24 * 60 * 60)

    retuned = SourceAnalysisFailureBackoff(
        settings.model_copy(update={"source_vision_timeout_seconds": 1800.0}),
        clock=lambda: now,
    )
    assert retuned.deferral(source) is None

    backoff.clear(source)
    assert backoff.deferral(source) is None


def test_analysis_failure_backoff_is_off_with_the_analysis_cache(tmp_path) -> None:
    settings = _preview_settings(tmp_path).model_copy(
        update={"source_analysis_cache_enabled": False}
    )
    backoff = SourceAnalysisFailureBackoff(settings)
    for _ in range(3):
        backoff.record_failure(_long_source())
    assert backoff.deferral(_long_source()) is None


@pytest.mark.asyncio
async def test_analysis_failure_without_a_message_keeps_the_class_only_form(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """An exception with no text must not leave a dangling "ClassName: )"."""

    downloader = _PreviewDownloader(tmp_path)
    settings = _preview_settings(tmp_path).model_copy(
        update={"source_preview_enabled": False}
    )
    service = SourceMediaAnalysisService(settings=settings, downloader=downloader)

    async def opaque_failure(*_args: object, **_kwargs: object) -> SourceMediaAnalysis:
        raise RuntimeError()

    monkeypatch.setattr(service, "analyze_file", opaque_failure)

    result = await service.analyze_candidates_detailed([_long_source()])
    await service.aclose()

    assert result.rejected[0].reason == "local analysis failed (RuntimeError)"


def test_analysis_failure_reason_is_bounded_even_for_provider_dumps() -> None:
    """A provider can raise with a transcript; a reason line is not the place.

    The audit layer redacts but never truncates payload strings, and the
    reasons snapshot keeps whole lines (the Telegram alert clips its display
    to 200 characters), so this cap is what keeps a yt-dlp dump out of the
    ledger itself.
    """

    reason = media_analysis_module._local_analysis_failure_reason(
        RuntimeError("x" * 1_000)
    )

    limit = media_analysis_module._FAILURE_REASON_MESSAGE_LIMIT
    assert reason == f"local analysis failed (RuntimeError: {'x' * limit})"


_REHYDRATION_STDERR = (
    b"ERROR: [TikTok] 7543212345678901234: Unable to extract universal data for "
    b"rehydration; please report this issue on https://github.com/yt-dlp/yt-dlp"
)


class _FakeYtdlpProcess:
    def __init__(self, returncode: int, stderr: bytes) -> None:
        self.returncode = returncode
        self.stderr_payload = stderr


def _install_flaky_ytdlp(
    monkeypatch: pytest.MonkeyPatch,
    *,
    failures: int,
) -> list[str]:
    """Fake the yt-dlp subprocess seam: fail N times, then produce an MP4."""

    attempts: list[str] = []

    async def fake_spawn(command, *, runtime=None, cwd=None) -> _FakeYtdlpProcess:
        attempts.append(command[-1])
        if len(attempts) <= failures:
            return _FakeYtdlpProcess(returncode=1, stderr=_REHYDRATION_STDERR)
        template = command[command.index("--output") + 1]
        Path(template.replace(".%(ext)s", ".mp4")).write_bytes(b"tiktok-video")
        return _FakeYtdlpProcess(returncode=0, stderr=b"")

    async def fake_communicate(process, *, timeout_seconds, timeout_message):
        return b"", process.stderr_payload

    monkeypatch.setattr("services.downloader.spawn_process", fake_spawn)
    monkeypatch.setattr(
        "services.downloader.communicate_with_cleanup", fake_communicate
    )
    retry_controller = getattr(SourceDownloadService._download_with_ytdlp, "retry", None)
    if retry_controller is not None:
        monkeypatch.setattr(retry_controller, "wait", wait_none())
    return attempts


def _flaky_download_settings(tmp_path) -> Settings:
    return _preview_settings(tmp_path).model_copy(
        update={
            "source_preview_enabled": False,
            "source_url_dns_validation_enabled": False,
            "tiktok_source_host_suffixes": {"tiktok.com"},
        }
    )


def _tiktok_source() -> SourceVideoAsset:
    return SourceVideoAsset(
        platform=Platform.TIKTOK,
        origin_account="example_creator_i",
        video_url="https://www.tiktok.com/@example_creator_i/video/7543212345678901234",
        source_id="7543212345678901234",
        duration_seconds=36,
        view_count=500_000,
        comment_count=1_000,
        save_count=10,
        audio_id="sound-1",
        raw_transcript="Alcaraz return winner.",
    )


@pytest.mark.asyncio
async def test_download_succeeding_on_second_attempt_yields_normal_analysis(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """One flaky rehydration failure must not cost the candidate its cycle."""

    service = SourceMediaAnalysisService(settings=_flaky_download_settings(tmp_path))
    attempts = _install_flaky_ytdlp(monkeypatch, failures=1)

    async def fake_analyze(*_args: object, **_kwargs: object) -> SourceMediaAnalysis:
        return _analysis(active_point=True)

    monkeypatch.setattr(service, "analyze_file", fake_analyze)

    result = await service.analyze_candidates_detailed([_tiktok_source()])
    await service.aclose()

    assert len(attempts) == 2
    assert result.rejected == ()
    assert len(result.accepted) == 1
    assert result.accepted[0].media_analysis is not None
    assert any("accepted source" in log for log in result.logs)


@pytest.mark.asyncio
async def test_exhausted_download_retries_reject_candidate_cleanly(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    service = SourceMediaAnalysisService(settings=_flaky_download_settings(tmp_path))
    attempts = _install_flaky_ytdlp(monkeypatch, failures=10)
    analyze_calls: list[object] = []

    async def fake_analyze(*args: object, **_kwargs: object) -> SourceMediaAnalysis:
        analyze_calls.append(args)
        return _analysis(active_point=True)

    monkeypatch.setattr(service, "analyze_file", fake_analyze)

    result = await service.analyze_candidates_detailed([_tiktok_source()])
    await service.aclose()

    assert len(attempts) == 3
    assert result.accepted == ()
    assert analyze_calls == []
    assert len(result.rejected) == 1
    # The failure reason names the yt-dlp cause since the diagnostics change;
    # the retry seam only guarantees the rejection is a genuine failure, so
    # assert the class-and-cause shape rather than the exact provider text.
    reason = result.rejected[0].reason
    assert reason.startswith("local analysis failed (RuntimeError: ")
    assert "Unable to extract universal data for rehydration" in reason
