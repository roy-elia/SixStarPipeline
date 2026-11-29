"""Mock-mode test for the self-hosted renderer producing a real placeholder file."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import pytest

import services.renderer as renderer_module
from config import Settings
from models import (
    CreativeBrief,
    Platform,
    SourceMediaAnalysis,
    SourceVideoAsset,
    SourceVisualAssessment,
    VideoEditClip,
    VideoEditRole,
)
from services.publisher import validate_local_video_source
from services.renderer import VideoRenderService
from services.video_inpainting import InpaintingOutcome
from services.rights_ledger import RightsGrant, RightsLedger
from services.watermark_policy import watermark_repair_policy_fingerprint
from services.watermark_quarantine import WatermarkQuarantineStore


def _install_watermark_template(root: Path, handle: str = "example_creator_i") -> Path:
    """Install a synthesised mark so the detector has something to scan for.

    Shape-specific detection is exercised in tests/test_renderer_watermark.py; the
    tests here only need a template to exist, because without one the detector
    short-circuits before it ever builds an ffmpeg command.
    """

    mask = bytearray(renderer_module._WATERMARK_FRAME_PIXELS)
    for index in range(8):
        for row in range(100, 131):
            offset = row * renderer_module._WATERMARK_SCAN_WIDTH + 100 + index * 11
            mask[offset : offset + 4] = b"\x01\x01\x01\x01"
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{handle}{renderer_module._WATERMARK_TEMPLATE_SUFFIX}"
    path.write_bytes(renderer_module.encode_watermark_template_pgm(bytes(mask)))
    return path


def _brief() -> CreativeBrief:
    source = SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account="example_creator_i",
        video_url="https://cdn.example.com/source.mp4",
        view_count=1,
        comment_count=1,
        save_count=1,
        audio_id="sound-1",
        raw_transcript="Alcaraz rips a return winner.",
    )
    return CreativeBrief(
        source=source,
        hook_text="Alcaraz return winner",
        clips=[VideoEditClip(start_time=0, end_time=30, overlay_text=None)],
        fact_checks=[],
    )


@pytest.mark.asyncio
async def test_mock_renderer_writes_validatable_file(tmp_path) -> None:
    settings = Settings(mock_mode=True, render_output_dir=tmp_path, _env_file=None)

    async with VideoRenderService(settings=settings) as renderer:
        asset = await renderer.render_video(_brief())

    assert asset.error_message is None
    assert asset.output_path is not None
    assert asset.content_sha256 is not None
    # The mock output must survive the same validation live approval/publishing use.
    resolved = validate_local_video_source(asset.output_path, settings)
    assert resolved.exists()
    assert resolved.stat().st_size > 0


def test_render_props_do_not_include_watermark_handle(tmp_path) -> None:
    settings = Settings(mock_mode=True, render_output_dir=tmp_path, _env_file=None)
    renderer = VideoRenderService(settings=settings)

    props = renderer._map_brief_to_props(
        _brief(),
        "source.mp4",
        source_width=1440,
        source_height=1800,
    )

    assert props["sourceSrc"] == "source.mp4"
    assert props["sourceWidth"] == 1440
    assert props["sourceHeight"] == 1800
    assert props["hookText"] == ""
    assert props["contextText"] == ""
    assert props["analysisText"] == ""
    assert props["clips"][0]["role"] == "primary"
    assert props["clips"][0]["playbackRate"] == 1.0
    assert "handle" not in props


def test_analysis_variant_maps_grounded_callout_into_remotion_props(
    tmp_path: Path,
) -> None:
    settings = Settings(
        mock_mode=True,
        render_output_dir=tmp_path,
        reviewer_feedback_path=tmp_path / "reviewer_feedback.sqlite",
        _env_file=None,
    )
    brief = _brief().model_copy(
        update={
            "format_variant": "analysis",
            "experiment_id": "analysis-edit-v1",
            "analysis_text": "Track the shot exchange",
        }
    )

    props = VideoRenderService(settings=settings)._map_brief_to_props(
        brief,
        "source.mp4",
    )

    assert props["analysisText"] == "Track the shot exchange"


def test_tiktok_render_props_disable_channel_branding(tmp_path) -> None:
    renderer = VideoRenderService(
        settings=Settings(mock_mode=True, render_output_dir=tmp_path, _env_file=None)
    )

    props = renderer._map_brief_to_props(
        _brief(),
        "source.mp4",
        show_channel_branding=False,
    )

    assert props["showChannelBranding"] is False
    assert props["showSubscribeCue"] is False


def test_youtube_sign_off_is_off_by_default_and_cue_is_separate(tmp_path) -> None:
    # The inherited sign-off asset reads "MADE BY @ALCARAZATTACK"; it must not
    # reach a Six Star upload unless the operator turns it on after replacing it.
    renderer = VideoRenderService(
        settings=Settings(mock_mode=True, render_output_dir=tmp_path, _env_file=None)
    )

    assert renderer._show_channel_sign_off(Platform.YOUTUBE_SHORTS) is False
    assert renderer._show_channel_sign_off(Platform.TIKTOK) is False

    props = renderer._map_brief_to_props(
        _brief(),
        "source.mp4",
        show_channel_branding=renderer._show_channel_sign_off(Platform.YOUTUBE_SHORTS),
        show_subscribe_cue=True,
    )

    assert props["showChannelBranding"] is False
    assert props["showSubscribeCue"] is True
    assert props["channelHandle"] == "@S6xStar"


def test_subscribe_cue_handle_is_configurable_and_validated(tmp_path) -> None:
    renderer = VideoRenderService(
        settings=Settings(
            mock_mode=True,
            render_output_dir=tmp_path,
            youtube_channel_handle="",
            _env_file=None,
        )
    )

    props = renderer._map_brief_to_props(_brief(), "source.mp4")

    assert props["channelHandle"] == ""
    with pytest.raises(ValueError):
        Settings(mock_mode=True, youtube_channel_handle="S6xStar", _env_file=None)


def test_youtube_sign_off_follows_the_setting_and_never_reaches_tiktok(
    tmp_path,
) -> None:
    renderer = VideoRenderService(
        settings=Settings(
            mock_mode=True,
            render_output_dir=tmp_path,
            youtube_channel_sign_off_enabled=True,
            _env_file=None,
        )
    )

    assert renderer._show_channel_sign_off(Platform.YOUTUBE_SHORTS) is True
    assert renderer._show_channel_sign_off(Platform.TIKTOK) is False


def test_configured_source_account_gets_bounded_cleanup_interval(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(
        mock_mode=True,
        render_output_dir=tmp_path,
        source_watermark_cleanup_accounts={"example_creator_d"},
        reviewer_feedback_path=tmp_path / "reviewer_feedback.sqlite",
        _env_file=None,
    )
    source = _brief().source.model_copy(update={"origin_account": "@Example_Creator_D"})
    brief = _brief().model_copy(update={"source": source})

    monkeypatch.setattr(
        renderer_module,
        "load_feedback_watermark_intervals",
        lambda _source, _settings: ((16.0, 21.0),),
    )

    intervals = VideoRenderService(settings=settings)._watermark_cleanup_intervals(
        brief
    )

    assert intervals == ((16.0, 21.0),)


def test_unconfigured_source_account_skips_watermark_cleanup(tmp_path) -> None:
    settings = Settings(mock_mode=True, render_output_dir=tmp_path, _env_file=None)

    intervals = VideoRenderService(settings=settings)._watermark_cleanup_intervals(
        _brief()
    )

    assert intervals == ()


def _clean_vision_brief():
    """A brief whose vision pass reports no foreign creator mark."""

    visual_assessment = SourceVisualAssessment(
        content_type="live_match",
        tennis_court_visible=True,
        active_point_visible=True,
        multiple_players_visible=True,
        scoreboard_or_match_context_visible=True,
        large_obstructive_text=False,
        ranking_or_list_format=False,
        persistent_decorative_text=False,
        foreign_watermark_visible=False,
        video_quality_score=9,
        action_score=9,
        vertical_fit_score=8,
        viral_moment_score=9,
        summary="A clean tennis point with no foreign creator mark.",
    )
    analysis = SourceMediaAnalysis(
        duration_seconds=36,
        width=1080,
        height=1350,
        fps=60,
        has_audio=True,
        mean_motion_score=10,
        peak_motion_score=30,
        recommended_start_time=0,
        recommended_end_time=36,
        technical_quality_score=90,
        visual_assessment=visual_assessment,
    )
    source = _brief().source.model_copy(update={"media_analysis": analysis})
    return _brief().model_copy(update={"source": source})


def test_clean_vision_assessment_blocks_cleanup_when_no_template_is_installed(
    tmp_path,
) -> None:
    """The historical rule still governs accounts with no stored mark.

    The allowlist alone is not evidence, and without a template there is no
    shape to match, so a clean vision verdict is all there is to go on.
    """

    settings = Settings(
        mock_mode=True,
        render_output_dir=tmp_path,
        # Must match the brief's own account, or this never reaches the vision
        # branch it is named for.
        source_watermark_cleanup_accounts={"example_creator_i"},
        source_watermark_template_dir=tmp_path / "templates",
        _env_file=None,
    )

    assert VideoRenderService(settings=settings)._should_clean_source_watermark(
        _clean_vision_brief()
    ) is False


@pytest.mark.parametrize(
    "template_suffix",
    [
        renderer_module._WATERMARK_TEMPLATE_SUFFIX,
        renderer_module._WATERMARK_CONTRAST_SUFFIX,
        renderer_module._WATERMARK_PERSIST_SUFFIX,
    ],
)
def test_an_installed_template_is_evidence_on_its_own(
    tmp_path, template_suffix: str
) -> None:
    """A stored mark outranks the vision verdict.

    Vision cannot tell a reposting creator's wordmark from a sponsor board or a
    tournament scoreboard, so a clean verdict is not evidence that a creator mark
    is absent. The stored shape is: it only matches that one creator's mark, and
    it matches nothing at all when no template is installed.
    """

    template_dir = tmp_path / "templates"
    template_dir.mkdir()
    mask = bytearray(renderer_module._WATERMARK_FRAME_PIXELS)
    for row in range(100, 141):
        offset = row * renderer_module._WATERMARK_SCAN_WIDTH + 100
        for column in range(0, 84, 6):
            mask[offset + column : offset + column + 3] = b"\x01\x01\x01"
    (
        template_dir / f"example_creator_i{template_suffix}"
    ).write_bytes(renderer_module.encode_watermark_template_pgm(bytes(mask)))

    settings = Settings(
        mock_mode=True,
        render_output_dir=tmp_path,
        source_watermark_cleanup_accounts={"example_creator_i"},
        source_watermark_template_dir=template_dir,
        # Production shape: without these, clean-source substitution takes
        # priority and the template check below is never reached.
        source_rights_confirmed=True,
        video_inpainting_backend="vsr_local",
        vsr_noncommercial_use_confirmed=True,
        _env_file=None,
    )

    assert VideoRenderService(settings=settings)._should_clean_source_watermark(
        _clean_vision_brief()
    ) is True


def test_a_template_for_another_account_is_not_evidence(tmp_path) -> None:
    template_dir = tmp_path / "templates"
    template_dir.mkdir()
    (
        template_dir / f"someone_else{renderer_module._WATERMARK_TEMPLATE_SUFFIX}"
    ).write_bytes(
        renderer_module.encode_watermark_template_pgm(
            bytes(renderer_module._WATERMARK_FRAME_PIXELS)
        )
    )

    settings = Settings(
        mock_mode=True,
        render_output_dir=tmp_path,
        source_watermark_cleanup_accounts={"example_creator_i"},
        source_watermark_template_dir=template_dir,
        # Production shape: without these, clean-source substitution takes
        # priority and the template check below is never reached.
        source_rights_confirmed=True,
        video_inpainting_backend="vsr_local",
        vsr_noncommercial_use_confirmed=True,
        _env_file=None,
    )

    assert VideoRenderService(settings=settings)._should_clean_source_watermark(
        _clean_vision_brief()
    ) is False


def test_watermark_feedback_disables_inpainting_cleanup(tmp_path, monkeypatch) -> None:
    settings = Settings(
        mock_mode=True,
        render_output_dir=tmp_path,
        source_watermark_cleanup_accounts={"example_creator_b"},
        _env_file=None,
    )
    monkeypatch.setattr(
        renderer_module,
        "feedback_requires_clean_source_substitution",
        lambda _settings: True,
    )

    assert VideoRenderService(settings=settings)._should_clean_source_watermark(
        _brief()
    ) is False


def _add_excision_grant(settings: Settings) -> RightsGrant:
    """Record the exact-source grant the destructive mark edits require."""

    now = datetime.now(timezone.utc)
    grant = RightsGrant(
        source_account="example_creator_d",
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platforms={Platform.TIKTOK},
        licensor="Rights owner",
        evidence_reference="contract-2026-07",
        valid_from=now - timedelta(minutes=1),
        valid_until=now + timedelta(days=30),
        territories={"cyprus"},
        derivative_edits_allowed=True,
        watermark_removal_allowed=True,
        commercial_use_allowed=True,
        audio_cleared=True,
        graphics_cleared=True,
    )
    RightsLedger(settings.rights_ledger_path).add(grant)
    return grant


@pytest.mark.asyncio
async def test_a_surviving_watermark_fails_the_render_instead_of_cutting_it_out(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The finished short is checked, never re-cut.

    Trimming the mark's span out of the render would drop footage the viewer
    came for, so a mark that survives the source repair fails the render and
    lets the next candidate through instead.
    """

    output_path = tmp_path / "render.mp4"
    output_path.write_bytes(b"original")
    settings = Settings(
        mock_mode=True,
        render_output_dir=tmp_path,
        source_rights_confirmed=True,
        approved_source_accounts={"example_creator_d"},
        source_watermark_cleanup_accounts={"example_creator_d"},
        rights_ledger_path=tmp_path / "rights.sqlite",
        source_watermark_quarantine_path=tmp_path / "quarantine.sqlite",
        destination_territory="cyprus",
        reviewer_feedback_path=tmp_path / "reviewer_feedback.sqlite",
        _env_file=None,
    )
    _add_excision_grant(settings)
    source = _brief().source.model_copy(
        update={"origin_account": "example_creator_d", "source_id": "video-1"}
    )
    brief = _brief().model_copy(
        update={
            "source": source,
            "clips": [VideoEditClip(start_time=0, end_time=36)],
        }
    )

    async def unexpected_spawn(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("the rendered short must never be re-encoded or cut")

    async def fake_detect(
        _self: VideoRenderService,
        _output_path: Path,
        *,
        source_account: str,
        duration_seconds: float,
    ) -> tuple[renderer_module._WatermarkCleanupRegion, ...]:
        return (
            renderer_module._WatermarkCleanupRegion(
                start=15.5,
                end=18.0,
                y_position=1490,
            ),
        )

    monkeypatch.setattr(
        renderer_module,
        "load_feedback_watermark_intervals",
        lambda _source, _settings: (),
    )
    monkeypatch.setattr(renderer_module, "spawn_process", unexpected_spawn)
    monkeypatch.setattr(
        VideoRenderService,
        "_detect_watermark_cleanup_regions",
        fake_detect,
    )

    with pytest.raises(RuntimeError, match="still visible"):
        await VideoRenderService(settings=settings)._verify_source_watermark_removed(
            output_path,
            brief,
            destination_platform=Platform.TIKTOK,
        )

    # The render is left exactly as it was; nothing was trimmed or blurred.
    assert output_path.read_bytes() == b"original"


@pytest.mark.asyncio
async def test_a_clean_render_passes_verification_untouched(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output_path = tmp_path / "render.mp4"
    output_path.write_bytes(b"original")
    settings = Settings(
        mock_mode=True,
        render_output_dir=tmp_path,
        source_rights_confirmed=True,
        approved_source_accounts={"example_creator_d"},
        source_watermark_cleanup_accounts={"example_creator_d"},
        rights_ledger_path=tmp_path / "rights.sqlite",
        source_watermark_quarantine_path=tmp_path / "quarantine.sqlite",
        destination_territory="cyprus",
        reviewer_feedback_path=tmp_path / "reviewer_feedback.sqlite",
        _env_file=None,
    )
    _add_excision_grant(settings)
    source = _brief().source.model_copy(
        update={"origin_account": "example_creator_d", "source_id": "video-1"}
    )
    brief = _brief().model_copy(
        update={
            "source": source,
            "clips": [VideoEditClip(start_time=0, end_time=36)],
        }
    )

    async def unexpected_spawn(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("a clean render must never be re-encoded")

    async def fake_detect(
        _self: VideoRenderService,
        _output_path: Path,
        *,
        source_account: str,
        duration_seconds: float,
    ) -> tuple[renderer_module._WatermarkCleanupRegion, ...]:
        return ()

    monkeypatch.setattr(
        renderer_module,
        "load_feedback_watermark_intervals",
        lambda _source, _settings: (),
    )
    monkeypatch.setattr(renderer_module, "spawn_process", unexpected_spawn)
    monkeypatch.setattr(
        VideoRenderService,
        "_detect_watermark_cleanup_regions",
        fake_detect,
    )

    notes = await VideoRenderService(
        settings=settings
    )._verify_source_watermark_removed(
        output_path,
        brief,
        destination_platform=Platform.TIKTOK,
    )

    assert notes == ()
    assert output_path.read_bytes() == b"original"


def test_a_source_within_budget_is_scanned_end_to_end(tmp_path) -> None:
    """The mark can animate anywhere, so a normal clip is searched whole.

    Only the approved window reaches the output, but the segment miner picks
    that window before detection runs, so bounding the scan to it would let a
    mark just outside the padding go unrepaired.
    """

    settings = Settings(
        mock_mode=True,
        render_output_dir=tmp_path,
        source_watermark_max_scan_seconds=300.0,
        _env_file=None,
    )
    analysis = SourceMediaAnalysis(
        duration_seconds=64,
        width=1920,
        height=1080,
        fps=30,
        has_audio=True,
        mean_motion_score=12,
        peak_motion_score=30,
        recommended_start_time=20,
        recommended_end_time=56,
        technical_quality_score=90,
    )
    source = _brief().source.model_copy(
        update={"duration_seconds": 64, "media_analysis": analysis}
    )
    brief = _brief().model_copy(
        update={
            "source": source,
            "clips": [VideoEditClip(start_time=20, end_time=56)],
        }
    )

    renderer = VideoRenderService(settings=settings)

    assert renderer._source_scan_window(brief, duration_seconds=64.0) == (0.0, 64.0)

    # Past the budget the scan falls back to the window it can actually use.
    long_settings = settings.model_copy(
        update={"source_watermark_max_scan_seconds": 30.0}
    )
    bounded = VideoRenderService(settings=long_settings)._source_scan_window(
        brief,
        duration_seconds=64.0,
    )
    assert bounded == (16.75, 58.0)

    # A time budget bounds the scan too, and by the cost of the work rather
    # than the length of the clip. The mask pass runs at a measured multiple of
    # realtime, so the budget converts to a number of seconds of footage.
    budgeted = VideoRenderService(
        settings=settings.model_copy(
            update={"source_watermark_detection_budget_seconds": 5.0}
        )
    )._source_scan_window(brief, duration_seconds=64.0)
    assert budgeted == (16.75, 58.0)

    # Whichever bound is tighter wins, and a generous budget leaves the
    # duration cap in charge so ordinary clips still scan end to end.
    unbudgeted = VideoRenderService(
        settings=settings.model_copy(
            update={"source_watermark_detection_budget_seconds": 600.0}
        )
    )._source_scan_window(brief, duration_seconds=64.0)
    assert unbudgeted == (0.0, 64.0)


@pytest.mark.asyncio
async def test_source_watermark_scan_decimates_first_and_bounds_its_output(
    tmp_path,
    monkeypatch,
) -> None:
    _install_watermark_template(tmp_path / "templates")
    settings = Settings(
        mock_mode=True,
        render_output_dir=tmp_path,
        source_watermark_template_dir=tmp_path / "templates",
        _env_file=None,
    )
    observed: dict[str, list[str]] = {}

    class _Process:
        returncode = 0

    async def fake_spawn(command, **_kwargs):
        observed["command"] = list(command)
        return _Process()

    async def fake_communicate(_process, *, timeout_seconds, timeout_message):
        # One blank whole-frame bit-packed scan frame: the detector reads
        # the entire normalised fit now, not the old 330x260 crop.
        return bytes(renderer_module._WATERMARK_MASK_FRAME_BYTES), b""

    monkeypatch.setattr(renderer_module, "spawn_process", fake_spawn)
    monkeypatch.setattr(renderer_module, "communicate_with_cleanup", fake_communicate)

    regions = await VideoRenderService(
        settings=settings
    )._detect_source_watermark_regions(
        tmp_path / "source.mp4",
        source_account="example_creator_i",
        duration_seconds=900.0,
    )

    assert regions == ()
    command = observed["command"]
    filter_graph = command[command.index("-vf") + 1]
    # Scaling every decoded frame before decimating burns the analysis budget.
    assert filter_graph.startswith("fps=4,")
    assert filter_graph.index("fps=") < filter_graph.index("scale=")
    assert command[command.index("-frames:v") + 1] == "3601"


@pytest.mark.asyncio
async def test_source_watermark_scan_is_bounded_to_the_usable_window(
    tmp_path,
    monkeypatch,
) -> None:
    _install_watermark_template(tmp_path / "templates")
    settings = Settings(
        mock_mode=True,
        render_output_dir=tmp_path,
        source_watermark_template_dir=tmp_path / "templates",
        _env_file=None,
    )
    analysis = SourceMediaAnalysis(
        duration_seconds=900,
        width=1920,
        height=1080,
        fps=30,
        has_audio=True,
        mean_motion_score=12,
        peak_motion_score=30,
        recommended_start_time=600,
        recommended_end_time=660,
        technical_quality_score=90,
    )
    source = _brief().source.model_copy(
        update={"duration_seconds": 900, "media_analysis": analysis}
    )
    brief = _brief().model_copy(
        update={
            "source": source,
            "clips": [VideoEditClip(start_time=610, end_time=646)],
        }
    )
    observed: dict[str, list[str]] = {}

    class _Process:
        returncode = 0

    async def fake_spawn(command, **_kwargs):
        observed["command"] = list(command)
        return _Process()

    async def fake_communicate(_process, *, timeout_seconds, timeout_message):
        # One blank whole-frame bit-packed scan frame: the detector reads
        # the entire normalised fit now, not the old 330x260 crop.
        return bytes(renderer_module._WATERMARK_MASK_FRAME_BYTES), b""

    monkeypatch.setattr(renderer_module, "spawn_process", fake_spawn)
    monkeypatch.setattr(renderer_module, "communicate_with_cleanup", fake_communicate)

    renderer = VideoRenderService(settings=settings)
    scan_start, scan_end = renderer._source_scan_window(
        brief,
        duration_seconds=900.0,
    )

    # The clip plan can only use [610, 660]; pad by the detector lead/tail.
    assert (scan_start, scan_end) == (606.75, 662.0)

    regions = await renderer._detect_source_watermark_regions(
        tmp_path / "source.mp4",
        source_account="example_creator_i",
        duration_seconds=900.0,
        scan_start=scan_start,
        scan_end=scan_end,
    )

    assert regions == ()
    command = observed["command"]
    assert command[command.index("-ss") + 1] == "606.750"
    # 55.25s of scan instead of 900s: 222 frames buffered rather than 3601.
    assert command[command.index("-frames:v") + 1] == "222"


def _sixty_four_second_brief():
    """A source the scan can afford whole, whose edit needs only part of it."""

    analysis = SourceMediaAnalysis(
        duration_seconds=64,
        width=1920,
        height=1080,
        fps=30,
        has_audio=True,
        mean_motion_score=12,
        peak_motion_score=30,
        recommended_start_time=20,
        recommended_end_time=56,
        technical_quality_score=90,
    )
    source = _brief().source.model_copy(
        update={"duration_seconds": 64, "media_analysis": analysis}
    )
    return _brief().model_copy(
        update={
            "source": source,
            "clips": [VideoEditClip(start_time=20, end_time=56)],
        }
    )


@pytest.mark.asyncio
async def test_selected_window_is_the_only_scan_when_its_frames_are_clean(
    tmp_path,
    monkeypatch,
) -> None:
    source_path = tmp_path / "source.mp4"
    source_path.write_bytes(b"source")
    settings = Settings(
        mock_mode=True,
        source_watermark_scan_cache_enabled=False,
        remotion_render_lock_path=tmp_path / "render.lock",
        _env_file=None,
    )
    windows: list[tuple[float, float]] = []

    async def detect(*_args, scan_start, scan_end, **_kwargs):
        windows.append((scan_start, scan_end))
        return ()

    renderer = VideoRenderService(settings=settings)
    monkeypatch.setattr(renderer, "_detect_source_watermark_regions", detect)

    regions, note = await renderer._scan_source_watermark_regions(
        source_path,
        brief=_sixty_four_second_brief(),
        source_account="example_creator_i",
        duration_seconds=64.0,
    )

    assert regions == ()
    assert note is None
    assert windows == [(16.75, 58.0)]


@pytest.mark.asyncio
async def test_a_mark_in_selected_footage_escalates_to_the_wider_scan(
    tmp_path,
    monkeypatch,
) -> None:
    source_path = tmp_path / "source.mp4"
    source_path.write_bytes(b"source")
    settings = Settings(
        mock_mode=True,
        source_watermark_scan_cache_enabled=False,
        remotion_render_lock_path=tmp_path / "render.lock",
        _env_file=None,
    )
    region = renderer_module._WatermarkCleanupRegion(
        start=25.0,
        end=28.0,
        y_position=1700,
    )
    windows: list[tuple[float, float]] = []

    async def detect(*_args, scan_start, scan_end, **_kwargs):
        windows.append((scan_start, scan_end))
        return (region,)

    renderer = VideoRenderService(settings=settings)
    monkeypatch.setattr(renderer, "_detect_source_watermark_regions", detect)

    regions, note = await renderer._scan_source_watermark_regions(
        source_path,
        brief=_sixty_four_second_brief(),
        source_account="example_creator_i",
        duration_seconds=64.0,
    )

    assert regions == (region,)
    assert windows == [(16.75, 58.0), (0.0, 64.0)]
    assert note is not None and "expanded" in note


@pytest.mark.asyncio
async def test_an_overrunning_scan_narrows_to_the_approved_window(
    tmp_path,
    monkeypatch,
) -> None:
    """An overrun costs the candidate its margin, not its life.

    The window is sized against a measured multiple of realtime, which holds on
    an idle machine and says nothing about a busy one. Three of eighteen renders
    between 1 and 13 August 2026 ended as `TimeoutError: source watermark timing
    analysis timed out`, each discarding a candidate that had already passed
    discovery, the quality gates, rights and vision. Narrowing to the window the
    edit draws from keeps the guarantee that matters — footage outside it cannot
    reach the output — at the cost of a scan that is less thorough about parts
    of the source nobody will see.
    """

    _install_watermark_template(tmp_path / "templates")
    settings = Settings(
        mock_mode=True,
        render_output_dir=tmp_path,
        source_watermark_template_dir=tmp_path / "templates",
        source_watermark_selected_window_first=False,
        _env_file=None,
    )
    commands: list[list[str]] = []

    class _Process:
        returncode = 0

    async def fake_spawn(command, **_kwargs):
        commands.append(list(command))
        return _Process()

    async def fake_communicate(_process, *, timeout_seconds, timeout_message):
        if len(commands) == 1:
            raise TimeoutError(timeout_message)
        return bytes(renderer_module._WATERMARK_MASK_FRAME_BYTES), b""

    monkeypatch.setattr(renderer_module, "spawn_process", fake_spawn)
    monkeypatch.setattr(renderer_module, "communicate_with_cleanup", fake_communicate)

    regions, note = await VideoRenderService(
        settings=settings
    )._scan_source_watermark_regions(
        tmp_path / "source.mp4",
        brief=_sixty_four_second_brief(),
        source_account="example_creator_i",
        duration_seconds=64.0,
    )

    assert regions == ()
    # The first attempt takes the whole 64s source; the retry takes [16.75, 58].
    assert len(commands) == 2
    assert commands[0][commands[0].index("-ss") + 1] == "0.000"
    assert commands[0][commands[0].index("-frames:v") + 1] == "257"
    assert commands[1][commands[1].index("-ss") + 1] == "16.750"
    assert commands[1][commands[1].index("-frames:v") + 1] == "166"
    assert note is not None
    assert "64.0s" in note and "41.2s" in note


@pytest.mark.asyncio
async def test_an_overrun_on_the_approved_window_still_fails_the_render(
    tmp_path,
    monkeypatch,
) -> None:
    """Past the approved window there is nothing left to narrow.

    Retrying the same window would spend the posting slot to arrive at the same
    answer, and skipping the scan would publish footage nothing has checked for
    another creator's mark. Failing is the only honest option left.
    """

    _install_watermark_template(tmp_path / "templates")
    settings = Settings(
        mock_mode=True,
        render_output_dir=tmp_path,
        source_watermark_template_dir=tmp_path / "templates",
        # Small enough that the first window is already the approved one.
        source_watermark_max_scan_seconds=30.0,
        _env_file=None,
    )
    attempts: list[list[str]] = []

    class _Process:
        returncode = 0

    async def fake_spawn(command, **_kwargs):
        attempts.append(list(command))
        return _Process()

    async def fake_communicate(_process, *, timeout_seconds, timeout_message):
        raise TimeoutError(timeout_message)

    monkeypatch.setattr(renderer_module, "spawn_process", fake_spawn)
    monkeypatch.setattr(renderer_module, "communicate_with_cleanup", fake_communicate)

    with pytest.raises(TimeoutError, match="timing analysis timed out"):
        await VideoRenderService(settings=settings)._scan_source_watermark_regions(
            tmp_path / "source.mp4",
            brief=_sixty_four_second_brief(),
            source_account="example_creator_i",
            duration_seconds=64.0,
        )

    assert len(attempts) == 1


@pytest.mark.asyncio
async def test_successful_source_watermark_scan_is_reused(
    tmp_path,
    monkeypatch,
) -> None:
    source_path = tmp_path / "source.mp4"
    source_path.write_bytes(b"identical-source")
    settings = Settings(
        mock_mode=True,
        render_output_dir=tmp_path,
        source_watermark_scan_cache_dir=tmp_path / "scan-cache",
        remotion_render_lock_path=tmp_path / "render.lock",
        _env_file=None,
    )
    calls = 0

    async def detect(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        return ()

    renderer = VideoRenderService(settings=settings)
    monkeypatch.setattr(renderer, "_detect_source_watermark_regions", detect)

    first = await renderer._scan_source_watermark_regions(
        source_path,
        brief=_sixty_four_second_brief(),
        source_account="example_creator_i",
        duration_seconds=64.0,
    )
    second = await renderer._scan_source_watermark_regions(
        source_path,
        brief=_sixty_four_second_brief(),
        source_account="example_creator_i",
        duration_seconds=64.0,
    )

    assert first == second == ((), None)
    assert calls == 1


@pytest.mark.asyncio
async def test_timed_out_source_watermark_scan_is_not_cached(
    tmp_path,
    monkeypatch,
) -> None:
    source_path = tmp_path / "source.mp4"
    source_path.write_bytes(b"identical-source")
    settings = Settings(
        mock_mode=True,
        render_output_dir=tmp_path,
        source_watermark_max_scan_seconds=30.0,
        source_watermark_scan_cache_dir=tmp_path / "scan-cache",
        remotion_render_lock_path=tmp_path / "render.lock",
        _env_file=None,
    )
    calls = 0

    async def timeout(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        raise TimeoutError("source watermark timing analysis timed out")

    renderer = VideoRenderService(settings=settings)
    monkeypatch.setattr(renderer, "_detect_source_watermark_regions", timeout)

    for _attempt in range(2):
        with pytest.raises(TimeoutError):
            await renderer._scan_source_watermark_regions(
                source_path,
                brief=_sixty_four_second_brief(),
                source_account="example_creator_i",
                duration_seconds=64.0,
            )

    assert calls == 2
    assert list((tmp_path / "scan-cache").glob("*.json")) == []


@pytest.mark.asyncio
async def test_bounded_source_scan_reports_absolute_source_times(
    tmp_path,
    monkeypatch,
) -> None:
    _install_watermark_template(tmp_path / "templates")
    settings = Settings(
        mock_mode=True,
        render_output_dir=tmp_path,
        source_watermark_template_dir=tmp_path / "templates",
        _env_file=None,
    )

    class _Process:
        returncode = 0

    async def fake_spawn(_command, **_kwargs):
        return _Process()

    async def fake_communicate(_process, *, timeout_seconds, timeout_message):
        return b"", b""

    def fake_regions(_payload, *, template, duration_seconds):
        assert template.account == "example_creator_i"
        return (
            renderer_module._WatermarkCleanupRegion(
                start=3.0,
                end=8.75,
                y_position=1435,
            ),
        )

    monkeypatch.setattr(renderer_module, "spawn_process", fake_spawn)
    monkeypatch.setattr(renderer_module, "communicate_with_cleanup", fake_communicate)
    monkeypatch.setattr(
        VideoRenderService,
        "_watermark_regions_from_mask_bytes",
        staticmethod(fake_regions),
    )

    regions = await VideoRenderService(
        settings=settings
    )._detect_source_watermark_regions(
        tmp_path / "source.mp4",
        source_account="example_creator_i",
        duration_seconds=900.0,
        scan_start=600.0,
        scan_end=660.0,
    )

    assert [(region.start, region.end) for region in regions] == [(603.0, 608.75)]


def test_source_inpainting_region_mapping_preserves_vertical_source_coordinates() -> None:
    regions = (
        renderer_module._WatermarkCleanupRegion(
            start=17.75,
            end=23.5,
            y_position=1435,
        ),
    )

    mapped = VideoRenderService._source_inpainting_regions(
        regions,
        source_width=1080,
        source_height=1920,
    )

    assert len(mapped) == 1
    assert mapped[0].start_time == 17.75
    assert mapped[0].end_time == 23.5
    assert (mapped[0].x, mapped[0].y) == (380, 1435)
    assert (mapped[0].width, mapped[0].height) == (330, 160)


def test_source_inpainting_requires_exact_active_rights_grant(tmp_path: Path) -> None:
    settings = Settings(
        mock_mode=True,
        video_inpainting_backend="propainter_local",
        source_rights_confirmed=True,
        approved_source_accounts={"licensed_source"},
        source_watermark_cleanup_accounts={"licensed_source"},
        propainter_noncommercial_use_confirmed=True,
        rights_ledger_path=tmp_path / "rights.sqlite",
        source_watermark_quarantine_path=tmp_path / "quarantine.sqlite",
        destination_territory="cyprus",
        _env_file=None,
    )
    source = _brief().source.model_copy(
        update={"origin_account": "licensed_source"}
    )
    brief = _brief().model_copy(update={"source": source})
    renderer = VideoRenderService(settings=settings)

    assert renderer._source_inpainting_grant(
        brief,
        destination_platform=Platform.TIKTOK,
    ) is None

    now = datetime.now(timezone.utc)
    RightsLedger(settings.rights_ledger_path).add(
        RightsGrant(
            source_account="licensed_source",
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platforms={Platform.TIKTOK},
            licensor="Rights owner",
            evidence_reference="contract-2026-07",
            valid_from=now - timedelta(minutes=1),
            valid_until=now + timedelta(days=30),
            territories={"cyprus"},
            derivative_edits_allowed=True,
            watermark_removal_allowed=True,
            commercial_use_allowed=True,
            audio_cleared=True,
            graphics_cleared=True,
        )
    )

    grant = renderer._source_inpainting_grant(
        brief,
        destination_platform=Platform.TIKTOK,
    )
    assert grant is not None
    assert grant.evidence_reference == "contract-2026-07"

    quarantine = WatermarkQuarantineStore(settings)
    fingerprint = watermark_repair_policy_fingerprint(settings)
    for index in range(settings.source_watermark_quarantine_failure_threshold):
        quarantine.record_mechanical_failure(
            "licensed_source",
            policy_fingerprint=fingerprint,
            reason=f"failed cleanup {index}",
        )
    assert renderer._source_inpainting_grant(
        brief,
        destination_platform=Platform.TIKTOK,
    ) is None


def test_learned_text_complaints_suppress_all_overlays(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(
        mock_mode=True,
        render_output_dir=tmp_path,
        render_burn_hook_text=True,
        _env_file=None,
    )
    monkeypatch.setattr(
        renderer_module,
        "feedback_prefers_clean_footage",
        lambda _settings: True,
    )
    brief = _brief().model_copy(
        update={
            "clips": [
                VideoEditClip(
                    start_time=0,
                    end_time=30,
                    overlay_text="Ranking text",
                )
            ]
        }
    )

    props = VideoRenderService(settings=settings)._map_brief_to_props(
        brief,
        "source.mp4",
    )

    assert props["hookText"] == ""
    assert props["clips"][0]["overlayText"] is None


def test_replay_role_enables_grounded_letterbox_context(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replay grounds the letterbox text when no clean-footage request exists.

    The precondition is pinned rather than assumed. Unpinned, this read the real
    reviewer-feedback store: one genuine `text_style` note there is enough for
    the clean-footage gate to suppress the text and fail a test that has nothing
    to do with feedback. Its sibling below covers the opposite case.
    """

    monkeypatch.setattr(
        "services.renderer.feedback_prefers_clean_footage",
        lambda _settings=None: False,
    )
    settings = Settings(mock_mode=True, render_output_dir=tmp_path, _env_file=None)
    brief = _brief().model_copy(
        update={
            "clips": [
                VideoEditClip(start_time=0, end_time=30),
                VideoEditClip(
                    start_time=27.5,
                    end_time=30,
                    role=VideoEditRole.REPLAY,
                    playback_rate=0.8,
                ),
            ]
        }
    )

    props = VideoRenderService(settings=settings)._map_brief_to_props(
        brief,
        "source.mp4",
    )

    assert props["contextText"] == "Alcaraz return winner"
    assert [clip["role"] for clip in props["clips"]] == ["primary", "replay"]
    assert props["clips"][1]["playbackRate"] == 0.8


@pytest.mark.asyncio
async def test_delivery_transcode_runs_only_above_telegram_limit(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output_path = tmp_path / "render.mp4"
    output_path.write_bytes(b"x" * 101)
    settings = Settings(
        mock_mode=True,
        telegram_max_video_bytes=100,
        render_output_dir=tmp_path,
        _env_file=None,
    )
    observed_command: list[str] = []

    class FakeProcess:
        returncode = 0

    async def fake_spawn(command: list[str]) -> FakeProcess:
        observed_command.extend(command)
        Path(command[-1]).write_bytes(b"small")
        return FakeProcess()

    async def fake_communicate(*_args: object, **_kwargs: object) -> tuple[bytes, bytes]:
        return b"", b""

    monkeypatch.setattr(renderer_module, "spawn_process", fake_spawn)
    monkeypatch.setattr(
        renderer_module,
        "communicate_with_cleanup",
        fake_communicate,
    )

    renderer = VideoRenderService(settings=settings)
    await renderer._fit_for_approval_delivery(output_path, duration_seconds=30)

    assert output_path.read_bytes() == b"small"
    assert "libx264" in observed_command
    assert output_path.stat().st_size <= settings.telegram_max_video_bytes


@pytest.mark.asyncio
async def test_final_watermark_scan_and_digest_use_telegram_ready_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _ladder_service(tmp_path, monkeypatch)
    events: list[str] = []
    observed_job: dict[str, object] = {}

    async def repair(*_args: object, **_kwargs: object) -> InpaintingOutcome:
        repaired = tmp_path / "repaired.mp4"
        repaired.write_bytes(b"repaired source")
        return InpaintingOutcome(applied=True, output_path=repaired)

    async def normalize(output: Path) -> None:
        events.append("normalize")
        assert output.read_bytes() == b"\x00" * 2048

    async def fit(output: Path, *, duration_seconds: float) -> None:
        del duration_seconds
        events.append("fit")
        output.write_bytes(b"telegram-ready")

    async def validate(output: Path, _settings: Settings):
        events.append("validate")
        assert output.read_bytes() == b"telegram-ready"
        return type(
            "Media",
            (),
            {"duration_seconds": 30.0, "width": 1080, "height": 1920},
        )()

    async def verify(
        output: Path,
        _brief: CreativeBrief,
        **_kwargs: object,
    ) -> tuple[str, ...]:
        events.append("verify")
        assert output.read_bytes() == b"telegram-ready"
        return ()

    async def invoke(job: dict, _path: Path) -> dict[str, object]:
        observed_job.update(job)
        output = Path(job["outputPath"])
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"\x00" * 2048)
        return {"status": "success", "outputPath": str(output)}

    monkeypatch.setattr(service._inpainting_adapter, "process_asset", repair)
    monkeypatch.setattr(service, "_invoke_remotion", invoke)
    monkeypatch.setattr(service, "_normalize_audio", normalize)
    monkeypatch.setattr(service, "_fit_for_approval_delivery", fit)
    monkeypatch.setattr(renderer_module, "validate_rendered_media", validate)
    monkeypatch.setattr(service, "_verify_source_watermark_removed", verify)

    asset = await service.render_video(_brief())

    assert asset.error_message is None
    assert events == ["normalize", "fit", "validate", "verify"]
    assert asset.content_sha256 == hashlib.sha256(b"telegram-ready").hexdigest()
    expected_bitrate = min(
        service.settings.remotion_video_bitrate_cap_bps,
        service._delivery_video_bitrate(30.0),
    )
    expected_kbps = (expected_bitrate + 999) // 1_000
    assert observed_job["videoBitrate"] == f"{expected_kbps}K"
    assert observed_job["encodingMaxRate"] == f"{expected_kbps}K"
    assert observed_job["encodingBufferSize"] == f"{expected_kbps * 2}K"
    assert observed_job["x264Preset"] == "medium"


@pytest.mark.asyncio
async def test_a_non_h264_source_is_re_encoded_before_rendering(tmp_path) -> None:
    """Chromium fails at HEVC by freezing, not by erroring.

    Remotion draws frames through Chromium, whose HEVC support depends on the
    host's decoders. When it cannot keep up it repeats the last decoded frame,
    so the render is a valid file that silently stops moving. A real 32s HEVC
    source produced a published-quality render frozen for 12 seconds in the
    middle, while ffmpeg read the same file cleanly end to end - nothing
    downstream could have caught it.
    """

    settings = Settings(mock_mode=True, render_output_dir=tmp_path, _env_file=None)
    renderer = VideoRenderService(settings=settings)
    source = tmp_path / "source.mp4"
    source.write_bytes(b"\x00" * 32)
    destination = tmp_path / "source.h264.mp4"

    commands: list[list[str]] = []

    class _Process:
        returncode = 0

    async def _spawn(command):
        commands.append(list(command))
        destination.write_bytes(b"\x00" * 64)
        return _Process()

    async def _communicate(_process, **_kwargs):
        return b"", b""

    with (
        mock.patch.object(renderer_module, "spawn_process", _spawn),
        mock.patch.object(renderer_module, "communicate_with_cleanup", _communicate),
    ):
        await renderer._transcode_source_for_renderer(
            source, destination, source_codec="hevc"
        )

    assert commands, "no ffmpeg command was issued"
    command = commands[0]
    assert "libx264" in command
    # The clip plan was built against the source's own timestamps, so the
    # transcode must not re-time the video or every cut moves.
    assert "cfr" in command
    assert str(destination) == command[-1]
    assert destination.stat().st_mode & 0o777 == 0o600


def test_only_h264_is_treated_as_directly_renderable() -> None:
    assert renderer_module._RENDERABLE_SOURCE_CODEC == "h264"


def test_replay_context_still_respects_a_clean_footage_request(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reviewer asking for no burned text must not be overridden by a replay.

    AlcarazEdit resolves the opening text as `contextText || hookText`, so
    contextText reaching the composition puts words on screen whatever hookText
    says. It used to be set for every editorial edit with no reference to the
    clean-footage feedback, which meant the one instruction a reviewer can give
    about burned text was silently ignored on exactly the edits most likely to
    carry it.
    """

    monkeypatch.setattr(
        "services.renderer.feedback_prefers_clean_footage",
        lambda _settings=None: True,
    )
    settings = Settings(mock_mode=True, render_output_dir=tmp_path, _env_file=None)
    brief = _brief().model_copy(
        update={
            "clips": [
                VideoEditClip(start_time=0, end_time=30),
                VideoEditClip(
                    start_time=27.5,
                    end_time=30,
                    role=VideoEditRole.REPLAY,
                    playback_rate=0.8,
                ),
            ]
        }
    )

    props = VideoRenderService(settings=settings)._map_brief_to_props(
        brief,
        "source.mp4",
    )

    assert props["contextText"] == ""
    assert props["hookText"] == ""
    # The replay itself is untouched; only the words over it are withheld.
    assert [clip["role"] for clip in props["clips"]] == ["primary", "replay"]


def test_props_carry_the_cover_rectangle_and_its_window(tmp_path) -> None:
    from services.renderer import _SourceMarkCover

    settings = Settings(mock_mode=True, render_output_dir=tmp_path, _env_file=None)
    renderer = VideoRenderService(settings=settings)

    props = renderer._map_brief_to_props(
        _brief(),
        "source.mp4",
        source_width=1080,
        source_height=1920,
        cover=_SourceMarkCover(
            x=820, y=1700, width=240, height=120, start=1.0, end=6.0
        ),
        cover_is_opaque=True,
    )

    assert props["channelMarkCover"] == {
        "x": 820,
        "y": 1700,
        "width": 240,
        "height": 120,
        "startInSeconds": 1.0,
        "endInSeconds": 6.0,
        "opaque": True,
    }


def test_props_omit_the_cover_when_no_mark_was_removed(tmp_path) -> None:
    settings = Settings(mock_mode=True, render_output_dir=tmp_path, _env_file=None)
    renderer = VideoRenderService(settings=settings)

    props = renderer._map_brief_to_props(
        _brief(), "source.mp4", source_width=1080, source_height=1920
    )

    assert props["channelMarkCover"] is None


def _ladder_service(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    region_kwargs: dict | None = None,
):
    """A renderer whose whole source chain is stubbed except the mark ladder.

    The ladder lives inline in ``render_video``, so reaching it means standing
    in for every heavy step around it. Tier 0 is disabled deliberately: a run
    that can shift its window never reaches the repair-versus-crop choice these
    tests are about.
    """

    settings = Settings(
        # mock_mode satisfies the live-publishing guards; mock_renderer=False
        # is what puts the real source chain, and its mark ladder, back in play.
        mock_mode=True,
        mock_renderer=False,
        render_output_dir=tmp_path,
        reviewer_feedback_path=tmp_path / "reviewer_feedback.sqlite",
        source_watermark_cleanup_accounts={"example_creator_i"},
        video_inpainting_backend="clean_plate_local",
        _env_file=None,
    )
    service = VideoRenderService(settings=settings)

    class _Downloader:
        def __init__(self, **_kwargs: object) -> None:
            pass

        async def download_source_video(self, _source: object, path: Path) -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"\x00" * 2048)

    class _Media:
        width = 1080
        height = 1920
        fps = 30.0
        duration_seconds = 40.0
        video_codec = "h264"

    async def probe(path: Path, _settings: object) -> _Media:
        del path
        return _Media()

    region = renderer_module._WatermarkCleanupRegion(
        **{
            "start": 1.0, "end": 6.0, "y_position": 1700,
            "x_position": 820, "width": 240, "height": 120,
            **(region_kwargs or {}),
        }
    )

    async def scan(*_args: object, **_kwargs: object):
        return (region,), None

    async def invoke(job: dict, _path: Path) -> dict[str, object]:
        output = Path(job["outputPath"])
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"\x00" * 2048)
        return {"outputPath": str(output), "durationInFrames": 900}

    monkeypatch.setattr(renderer_module, "SourceDownloadService", _Downloader)
    monkeypatch.setattr(renderer_module, "probe_media_file", probe)
    monkeypatch.setattr(service, "_scan_source_watermark_regions", scan)
    monkeypatch.setattr(service, "_clean_window_shift", lambda *a, **k: None)
    monkeypatch.setattr(
        service,
        "_source_watermark_removal_grant",
        lambda *a, **k: mock.Mock(grant_id="grant-1234567890abcdef"),
    )
    monkeypatch.setattr(service, "_invoke_remotion", invoke)
    return service


@pytest.mark.asyncio
async def test_a_detected_mark_is_repaired_before_it_is_cropped(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cropping is the fallback now, not the preference.

    A crop is permanent and applies to every frame, including all the ones the
    mark was never on. A repair costs only the rectangle it already occupied.
    """

    service = _ladder_service(tmp_path, monkeypatch)
    cropped: list[bool] = []

    async def never_crop(*_args: object, **_kwargs: object):
        cropped.append(True)
        return None

    async def repair(*_args: object, **kwargs: object):
        assert kwargs["damage_tolerated"] is True
        return InpaintingOutcome(
            applied=True, output_path=tmp_path / "repaired.mp4"
        )

    (tmp_path / "repaired.mp4").write_bytes(b"\x00" * 2048)
    monkeypatch.setattr(service, "_frame_out_source_mark", never_crop)
    monkeypatch.setattr(service._inpainting_adapter, "process_asset", repair)

    # The render tail past the ladder is covered elsewhere; what this asserts
    # is which tier ran, which the processing notes record either way.
    asset = await service.render_video(_brief())

    assert cropped == [], "the crop tier ran even though the repair succeeded"
    assert any("cleanly" in note for note in asset.processing_notes), (
        asset.processing_notes
    )


@pytest.mark.asyncio
async def test_strict_quality_refuses_a_repair_without_independent_qa(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _ladder_service(tmp_path, monkeypatch)
    service.settings = service.settings.model_copy(
        update={"source_watermark_quality_profile": "strict"}
    )

    async def repair(*_args: object, **kwargs: object):
        assert kwargs["damage_tolerated"] is False
        return InpaintingOutcome(
            applied=True,
            output_path=tmp_path / "repaired.mp4",
        )

    (tmp_path / "repaired.mp4").write_bytes(b"\x00" * 2048)
    monkeypatch.setattr(service._inpainting_adapter, "process_asset", repair)

    asset = await service.render_video(_brief())

    assert asset.failure_kind == "watermark_removal"
    assert "independent repair QA" in (asset.error_message or "")


@pytest.mark.asyncio
async def test_a_dirty_repair_ships_under_a_cover_instead_of_failing(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The case that used to cost the candidate outright."""

    service = _ladder_service(tmp_path, monkeypatch)

    async def dirty_repair(*_args: object, **_kwargs: object):
        return InpaintingOutcome(
            applied=True,
            output_path=tmp_path / "repaired.mp4",
            introduced_darkness=0.33,
        )

    (tmp_path / "repaired.mp4").write_bytes(b"\x00" * 2048)
    monkeypatch.setattr(service._inpainting_adapter, "process_asset", dirty_repair)

    asset = await service.render_video(_brief())

    assert any(
        "covered the remainder" in note for note in asset.processing_notes
    ), asset.processing_notes


@pytest.mark.asyncio
async def test_a_failed_repair_falls_through_to_the_crop(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A VSR timeout used to end the run; losing a strip beats losing the clip."""

    service = _ladder_service(tmp_path, monkeypatch)

    async def failed_repair(*_args: object, **_kwargs: object):
        return InpaintingOutcome(
            applied=False, fallback_reason="VSR processing timed out"
        )

    async def crop(*_args: object, **_kwargs: object):
        return (0, 0, 1080, 1330)

    monkeypatch.setattr(service._inpainting_adapter, "process_asset", failed_repair)
    monkeypatch.setattr(service, "_frame_out_source_mark", crop)

    asset = await service.render_video(_brief())

    assert any(
        "after the repair did not land" in note for note in asset.processing_notes
    ), asset.processing_notes


@pytest.mark.asyncio
async def test_crop_and_repair_both_require_explicit_watermark_removal_permission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _ladder_service(tmp_path, monkeypatch)
    monkeypatch.setattr(
        service,
        "_source_watermark_removal_grant",
        lambda *args, **kwargs: None,
    )

    async def forbidden(*_args: object, **_kwargs: object):
        raise AssertionError("destructive watermark cleanup must not run")

    monkeypatch.setattr(service._inpainting_adapter, "process_asset", forbidden)
    monkeypatch.setattr(service, "_frame_out_source_mark", forbidden)

    asset = await service.render_video(_brief())

    assert asset.failure_kind == "watermark_removal"
    assert asset.source_mark_unrepairable is True
    assert "explicitly permits watermark removal" in (asset.error_message or "")


def test_subscribe_cue_is_off_by_default_on_every_destination(tmp_path) -> None:
    # The owner rejected the SUBSCRIBE pop-up on the first Six Star candidate.
    renderer = VideoRenderService(
        settings=Settings(mock_mode=True, render_output_dir=tmp_path, _env_file=None)
    )

    assert renderer._show_subscribe_cue(Platform.YOUTUBE_SHORTS) is False
    assert renderer._show_subscribe_cue(Platform.TIKTOK) is False

    props = renderer._map_brief_to_props(
        _brief(),
        "source.mp4",
        show_channel_branding=renderer._show_channel_sign_off(Platform.YOUTUBE_SHORTS),
        show_subscribe_cue=renderer._show_subscribe_cue(Platform.YOUTUBE_SHORTS),
    )

    assert props["showChannelBranding"] is False
    assert props["showSubscribeCue"] is False


def test_subscribe_cue_follows_the_setting_and_never_reaches_tiktok(tmp_path) -> None:
    renderer = VideoRenderService(
        settings=Settings(
            mock_mode=True,
            render_output_dir=tmp_path,
            youtube_subscribe_cue_enabled=True,
            _env_file=None,
        )
    )

    assert renderer._show_subscribe_cue(Platform.YOUTUBE_SHORTS) is True
    assert renderer._show_subscribe_cue(Platform.TIKTOK) is False
