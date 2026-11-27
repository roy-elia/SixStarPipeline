"""GTA clip check: GTA 6 only, something has to happen, no face-cam commentary.

Every Claude call is faked; nothing here reaches the network.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from config import Settings
from services import anthropic_llm
from services.anthropic_errors import AnthropicCallFailed
from services.api_spend import ApiBudgetExhausted
from services.gta_clip_check import (
    COMMENTARY_REASON,
    NEGATIVE_EXAMPLES,
    NOT_GTA6_REASON,
    NOTHING_HAPPENS_REASON,
    OLDER_GTA_REASON,
    GtaClipVerdict,
    build_prompt,
    rejection_reason,
)
from services.media_analysis import (
    HardMediaRequirementError,
    SourceMediaAnalysisService,
    VisionAssessmentUnavailable,
)
from services.media_analysis_cache import _analysis_settings_fingerprint
from test_media_analysis import _preview_settings, _PreviewDownloader


def _verdict(**overrides: Any) -> GtaClipVerdict:
    fields: dict[str, Any] = {
        "game": "gta6",
        "moment": "clear_moment",
        "commentary": False,
    }
    fields.update(overrides)
    return GtaClipVerdict(**fields)


def test_rejection_reasons_are_fixed_text() -> None:
    assert rejection_reason(_verdict()) is None
    assert rejection_reason(_verdict(game="unsure")) is None
    assert rejection_reason(_verdict(moment="unsure")) is None
    assert rejection_reason(_verdict(game="older_gta")) == OLDER_GTA_REASON
    assert rejection_reason(_verdict(game="other_game")) == NOT_GTA6_REASON
    assert rejection_reason(_verdict(game="not_gameplay")) == NOT_GTA6_REASON
    assert rejection_reason(_verdict(commentary=True)) == COMMENTARY_REASON
    assert rejection_reason(_verdict(moment="nothing_happens")) == NOTHING_HAPPENS_REASON


def test_prompt_carries_the_owner_rejected_examples() -> None:
    prompt = build_prompt(6)

    assert "These 6 frames" in prompt
    assert NEGATIVE_EXAMPLES
    for example in NEGATIVE_EXAMPLES:
        assert example in prompt
    assert "tank" in prompt


def test_enabling_the_check_rejudges_cached_analyses() -> None:
    off = Settings(mock_mode=True, _env_file=None)
    on = off.model_copy(update={"gta_clip_check_enabled": True})

    assert _analysis_settings_fingerprint(off) != _analysis_settings_fingerprint(on)


def test_check_model_must_have_a_pinned_price() -> None:
    with pytest.raises(ValueError):
        Settings(mock_mode=True, gta_clip_check_model="not-a-model", _env_file=None)


def _service(tmp_path: Path) -> SourceMediaAnalysisService:
    settings = _preview_settings(tmp_path).model_copy(
        update={
            "gta_clip_check_enabled": True,
            "anthropic_spend_ledger_path": tmp_path / "runs" / "api_spend.sqlite",
        }
    )
    return SourceMediaAnalysisService(
        settings=settings, downloader=_PreviewDownloader(tmp_path)
    )


def _patch(
    monkeypatch: pytest.MonkeyPatch,
    service: SourceMediaAnalysisService,
    outcome: Any,
    calls: list[dict[str, Any]],
) -> None:
    async def fake_frames(path, frame_dir, start, end, *, frame_count=None):
        frames = []
        for index in range(frame_count or 4):
            frame = Path(frame_dir) / f"frame-{index:02d}.jpg"
            frame.write_bytes(b"\xff\xd8fake")
            frames.append(frame)
        return frames

    async def fake_call(**kwargs: Any) -> Any:
        calls.append(kwargs)
        if isinstance(outcome, BaseException):
            raise outcome
        return anthropic_llm.ClaudeResult(
            parsed=outcome,
            text="",
            model="claude-sonnet-5-5",
            stop_reason="end_turn",
            cost_usd=Decimal("0.004"),
            input_tokens=1,
            output_tokens=1,
            cache_creation_input_tokens=0,
            cache_read_input_tokens=0,
        )

    monkeypatch.setattr(service, "_extract_vision_frames", fake_frames)
    monkeypatch.setattr(anthropic_llm, "call_claude_structured", fake_call)


@pytest.mark.asyncio
async def test_check_sends_frames_and_maps_the_verdict(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    service = _service(tmp_path)
    calls: list[dict[str, Any]] = []
    _patch(
        monkeypatch,
        service,
        {"game": "older_gta", "moment": "clear_moment", "commentary": False},
        calls,
    )

    reason = await service._gta_clip_check(
        tmp_path / "clip.mp4", start_time=1.0, end_time=31.0
    )
    await service.aclose()

    assert reason == OLDER_GTA_REASON
    (call,) = calls
    assert call["model"] == "claude-sonnet-5-5"
    assert call["purpose"] == "vision:gta_clip_check"
    images = [part for part in call["user_content"] if part["type"] == "image"]
    assert len(images) == 6
    # Frames never outlive the check.
    assert not list(service.settings.source_cache_dir.glob(".gta-clip-check-*"))


@pytest.mark.asyncio
async def test_a_passing_clip_returns_no_reason(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    service = _service(tmp_path)
    _patch(
        monkeypatch,
        service,
        {"game": "gta6", "moment": "clear_moment", "commentary": False},
        [],
    )

    assert (
        await service._gta_clip_check(tmp_path / "c.mp4", start_time=0, end_time=30)
        is None
    )
    await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "stops_cycle"),
    [
        (ApiBudgetExhausted("daily", Decimal("0.01"), Decimal("0")), True),
        (AnthropicCallFailed("refusal", category="general_harms"), False),
        (AnthropicCallFailed("timeout"), False),
    ],
)
async def test_a_check_that_cannot_run_is_never_a_pass(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    error: BaseException,
    stops_cycle: bool,
) -> None:
    service = _service(tmp_path)
    _patch(monkeypatch, service, error, [])

    with pytest.raises(VisionAssessmentUnavailable) as raised:
        await service._gta_clip_check(tmp_path / "c.mp4", start_time=0, end_time=30)
    await service.aclose()

    assert raised.value.stops_cycle is stops_cycle


@pytest.mark.asyncio
async def test_malformed_output_is_not_a_pass(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    service = _service(tmp_path)
    _patch(monkeypatch, service, {"game": "gta6"}, [])

    with pytest.raises(VisionAssessmentUnavailable):
        await service._gta_clip_check(tmp_path / "c.mp4", start_time=0, end_time=30)
    await service.aclose()


def test_rejection_is_a_hard_gate_the_candidate_loop_caches() -> None:
    # analyze_file raises this type so the reason is recorded verbatim as a
    # negative verdict instead of "local analysis failed".
    assert issubclass(HardMediaRequirementError, ValueError)


async def _analyze_with_check(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    reason: str | None,
    preview_mode: bool = False,
) -> tuple[Any, list[dict[str, Any]]]:
    from models import Platform, SourceVideoAsset
    from services.media_analysis_cache import SourceMediaAnalysisCache

    settings = Settings(
        mock_mode=True,
        gta_clip_check_enabled=True,
        source_min_mean_motion=0,
        source_cache_dir=tmp_path / "cache",
        _env_file=None,
    )
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = settings
    service._analysis_cache = SourceMediaAnalysisCache(settings)
    service._vision_candidate_count = 0
    source = SourceVideoAsset(
        platform=Platform.TIKTOK,
        origin_account="example_creator_t",
        video_url="https://www.tiktok.com/@example_creator_t/video/7000000000000000013",
        source_id="7000000000000000013",
        view_count=400_000,
        comment_count=1,
        save_count=0,
        audio_id="tank",
        raw_transcript="GTA 6 tank gameplay and 6 star wanted level. #gta6",
    )
    checks: list[dict[str, Any]] = []

    async def fake_probe(_path: Path) -> dict[str, object]:
        return {
            "duration_seconds": 36.0,
            "width": 1080,
            "height": 1920,
            "fps": 30.0,
            "bitrate_bps": 5_000_000,
            "has_audio": True,
        }

    async def fake_video_signal(_path, _duration, *, scan_window=None):
        return [(float(index), 8.0) for index in range(36)], [], [], None

    async def fake_audio_signal(_path, *, scan_window=None):
        return -18.0, [(float(index), -18.0) for index in range(36)]

    async def fake_check(path, *, start_time, end_time):
        checks.append({"start": start_time, "end": end_time})
        return reason

    monkeypatch.setattr(service._analysis_cache, "load", lambda *_a: None)
    monkeypatch.setattr(service._analysis_cache, "store", lambda *_a: None)
    monkeypatch.setattr(service, "_probe", fake_probe)
    monkeypatch.setattr(service, "_analyze_video_signal", fake_video_signal)
    monkeypatch.setattr(service, "_analyze_audio_signal", fake_audio_signal)
    monkeypatch.setattr(service, "_gta_clip_check", fake_check)

    result = await service.analyze_file(
        tmp_path / "source.mp4", source, preview_mode=preview_mode
    )
    return result, checks


@pytest.mark.asyncio
async def test_analysis_rejects_the_owner_rejected_kind_of_clip(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with pytest.raises(HardMediaRequirementError, match="face-cam commentary"):
        await _analyze_with_check(monkeypatch, tmp_path, reason=COMMENTARY_REASON)


@pytest.mark.asyncio
async def test_analysis_passes_a_clip_the_check_passes_and_skips_previews(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result, checks = await _analyze_with_check(monkeypatch, tmp_path, reason=None)
    assert result.duration_seconds == 36.0
    assert len(checks) == 1
    assert checks[0]["end"] > checks[0]["start"]

    _, preview_checks = await _analyze_with_check(
        monkeypatch, tmp_path, reason=COMMENTARY_REASON, preview_mode=True
    )
    assert preview_checks == []
