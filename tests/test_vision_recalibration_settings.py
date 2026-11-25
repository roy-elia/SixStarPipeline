"""Vision recalibration settings: all default off, and each does only its job.

Every Claude call is faked; nothing here reaches the network or a model.
"""

from __future__ import annotations

import math
from decimal import Decimal
from pathlib import Path
from typing import Any

import anthropic
import pytest
from pydantic import ValidationError

import replay_vision
from config import Settings
from models import SourceMediaAnalysis
from services import anthropic_llm
from services import media_analysis as media_analysis_module
from services.media_analysis import SourceMediaAnalysisService
from services.source_quality import filter_source_quality
from test_media_analysis import _analysis, _gate, _long_source, _visual_assessment

THRESHOLD = 6


def _tribute(**updates: object):
    """A post-match montage of real footage: no live point, a strong story."""

    return _visual_assessment(
        content_type="reaction",
        active_point_visible=False,
        multiple_players_visible=False,
        shot_exchange_visible=False,
        point_payoff_visible=False,
        coherent_single_moment=False,
        action_score=3,
        viral_moment_score=7,
        vertical_fit_score=7,
        summary="Post-match montage of celebrations on court.",
    ).model_copy(update=updates)


def _edit_gate(**overrides: object) -> SourceMediaAnalysisService:
    return _gate(
        source_vision_enabled=True,
        source_vision_admit_edit_formats=True,
        **overrides,
    )


def _with(assessment, **updates: object) -> SourceMediaAnalysis:
    return _analysis(active_point=True).model_copy(
        update={"visual_assessment": assessment, **updates}
    )


# --- defaults --------------------------------------------------------------


def test_every_new_setting_defaults_off() -> None:
    settings = Settings(_env_file=None)
    assert settings.anthropic_vision_frame_count is None
    assert settings.anthropic_vision_reassess_only_when_contradicted is False
    assert settings.anthropic_vision_contact_sheet_wording is False
    assert settings.source_vision_admit_edit_formats is False


def test_edit_formats_need_vision() -> None:
    with pytest.raises(ValidationError, match="SOURCE_VISION_ADMIT_EDIT_FORMATS"):
        Settings(
            _env_file=None,
            source_vision_enabled=False,
            source_vision_required=False,
            source_vision_admit_edit_formats=True,
        )


def test_claude_frame_count_is_bounded() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, anthropic_vision_frame_count=3)


# --- edit-format rule ------------------------------------------------------


def test_single_live_point_rule_is_unchanged_when_off() -> None:
    gate = _gate()
    assert gate._rejection_reason(_with(_tribute())) == (
        "local vision found no active competitive tennis point"
    )


def test_edit_format_is_admitted_when_on() -> None:
    gate = _edit_gate()
    assert gate._rejection_reason(_with(_tribute())) is None


@pytest.mark.parametrize(
    ("updates", "reason"),
    [
        # Without a court it is not an edit format, so the live-point rule applies.
        ({"tennis_court_visible": False}, "no active competitive tennis point"),
        ({"content_type": "graphics"}, "no active competitive tennis point"),
        ({"content_type": "slideshow"}, "no active competitive tennis point"),
        ({"content_type": "unknown"}, "no active competitive tennis point"),
        ({"persistent_decorative_text": True}, "persistent decorative source text"),
        ({"large_obstructive_text": True}, "text obstructing the tennis action"),
        ({"ranking_or_list_format": True}, "pre-edited ranking or list format"),
        ({"foreign_watermark_visible": True}, "foreign"),
        ({"viral_moment_score": THRESHOLD - 1}, "no strong complete tennis moment"),
        ({"vertical_fit_score": THRESHOLD - 1}, "unsafe zoomed or distorted"),
    ],
)
def test_edit_format_still_needs_every_other_gate(updates: dict, reason: str) -> None:
    gate = _edit_gate(reject_preedited_source_formats=True)
    rejection = gate._rejection_reason(_with(_tribute(**updates)))
    assert rejection is not None and reason in rejection


def test_edit_format_skips_only_the_live_point_quality_penalty() -> None:
    analysis = _with(_tribute(), technical_quality_score=60)
    waived = analysis.combined_quality_score(admitted_edit_format=True)
    assert analysis.quality_score == analysis.combined_quality_score()
    # 20 semantic points weigh 0.6 in the combined score.
    assert waived == pytest.approx(analysis.quality_score + 12.0)
    off = _gate(source_analysis_min_score=waived - 1)
    on = _edit_gate(source_analysis_min_score=waived - 1)
    assert off._rejection_reason(analysis) == "combined media quality score is too low"
    assert on._rejection_reason(analysis) is None


def test_edit_format_montage_may_cut_often_but_not_past_the_ceiling() -> None:
    on = _edit_gate()
    montage = _with(_tribute(), scene_change_count=17)
    assert _gate()._rejection_reason(montage) is not None
    assert on._rejection_reason(montage) is None
    too_many = _with(
        _tribute(),
        scene_change_count=on.settings.source_vision_salvage_max_scene_change_count + 1,
    )
    assert on._rejection_reason(too_many) == (
        "source exceeds the high-edit transition safety ceiling"
    )


def test_source_filter_keeps_an_admitted_edit_only_when_on() -> None:
    video = _long_source().model_copy(
        update={"media_analysis": _with(_tribute()), "like_count": 50_000}
    )

    def kept(**settings: object) -> int:
        result, _logs = filter_source_quality(
            [video],
            settings=Settings(
                _env_file=None,
                source_vision_enabled=True,
                source_vision_required=True,
                # Inherited tennis caption; this test is about the edit gate.
                source_require_gta6_mention=False,
                **settings,
            ),
            allow_mineable_long_sources=True,
            allow_stale_sources=True,
            allow_recent_sources=True,
        )
        return len(result)

    assert kept() == 0
    assert kept(source_vision_admit_edit_formats=True) == 1


# --- the full single-window flow, with every Claude request faked ------------


def _reply(label: str, call_index: int) -> dict[str, Any]:
    """Replies that make the flow send every request it can."""

    if label == "vision":
        return _visual_assessment(
            shot_exchange_visible=call_index > 0,
            point_payoff_visible=False,
            action_score=7,
            viral_moment_score=THRESHOLD,
            vertical_fit_score=THRESHOLD - 1,
            persistent_decorative_text=True,
            foreign_watermark_visible=True,
            summary="Players on court.",
        ).model_dump(mode="json")
    return {
        "payoff": {
            "point_concluded_or_result_visible": True,
            "meaningful_reaction_visible": False,
            "point_still_in_progress": False,
            "evidence_text": "Winner lands.",
        },
        "creator-text": {
            "large_creator_text_obstructs_action": False,
            "ranking_or_list_visible": False,
            "persistent_decorative_creator_text": False,
            "only_normal_broadcast_graphics": True,
            "evidence_text": "Scoreboard only.",
        },
        "watermark": {
            "foreign_social_watermark_visible": False,
            "normal_broadcast_branding_only": True,
        },
        "framing": {
            "natural_proportions": True,
            "safe_with_contain_letterboxing": True,
            "tight_crop_zoom_or_distortion": False,
            "evidence_text": "Full court.",
        },
    }[label]


def _claude_service(tmp_path: Path, **updates: object) -> SourceMediaAnalysisService:
    service = object.__new__(SourceMediaAnalysisService)
    service.settings = Settings(
        mock_mode=True,
        source_vision_enabled=True,
        source_vision_required=True,
        source_vision_provider="anthropic",
        source_cache_dir=tmp_path / "sources",
        anthropic_spend_ledger_path=tmp_path / "api_spend.sqlite",
        _env_file=None,
        **updates,
    )
    return service


async def _drive(
    monkeypatch: pytest.MonkeyPatch,
    service: SourceMediaAnalysisService,
    *,
    transcript: str = "A rally.",
    replies: Any = _reply,
):
    """Run the real single-window flow; return the requests it sent."""

    sent: list[dict[str, Any]] = []
    frame_counts: list[int | None] = []

    async def extract(_path, output_dir, _start, _end, *, frame_count=None):
        frame_counts.append(frame_count)
        count = frame_count or service.settings.source_vision_frame_count
        paths = []
        for index in range(count):
            path = output_dir / f"frame-{index:02d}.jpg"
            path.write_bytes(b"jpeg")
            paths.append(path)
        return paths

    async def sheets(frame_paths, *, output_dir, prefix):
        return ["sheet"] * math.ceil(len(frame_paths) / 4)

    async def no_payoff_sheet(**_kwargs):
        raise ValueError("no focused payoff sheet")

    async def no_caption(_frames):
        return False

    async def fake_call(**kwargs: Any) -> anthropic_llm.ClaudeResult:
        label = kwargs["purpose"].removeprefix("vision:")
        index = sum(call["label"] == label for call in sent)
        sent.append({"label": label, **kwargs})
        return anthropic_llm.ClaudeResult(
            parsed=replies(label, index),
            text="",
            model=kwargs["model"],
            stop_reason="end_turn",
            cost_usd=Decimal("0"),
            input_tokens=1,
            output_tokens=1,
            cache_creation_input_tokens=0,
            cache_read_input_tokens=0,
        )

    monkeypatch.setattr(service, "_extract_vision_frames", extract)
    monkeypatch.setattr(service, "_encode_contact_sheets", sheets)
    monkeypatch.setattr(service, "_payoff_contact_images", no_payoff_sheet)
    monkeypatch.setattr(service, "_burned_in_caption_visible", no_caption)
    monkeypatch.setattr(
        media_analysis_module, "feedback_requires_watermark_scan", lambda _s: False
    )
    monkeypatch.setattr(anthropic_llm, "call_claude_structured", fake_call)
    source = _long_source().model_copy(update={"raw_transcript": transcript})
    assessment = await service._assess_with_local_vision(
        path=Path("source.mp4"), source=source, start_time=0.0, end_time=30.0
    )
    return assessment, sent, frame_counts


def _prompt(call: dict[str, Any]) -> str:
    return next(b["text"] for b in call["user_content"] if b["type"] == "text")


@pytest.mark.asyncio
@pytest.mark.parametrize("frame_count", [None, 8, 16])
async def test_replay_ceiling_covers_every_request_the_flow_can_send(
    monkeypatch: pytest.MonkeyPatch, tmp_path, frame_count: int | None
) -> None:
    service = _claude_service(
        tmp_path,
        anthropic_vision_frame_count=frame_count,
        anthropic_vision_contact_sheet_wording=True,
        source_vision_admit_edit_formats=True,
    )
    # The longest source text the prompt admits, in four-byte characters.
    _assessment, sent, _counts = await _drive(
        monkeypatch, service, transcript="\U0001d11e" * 1000
    )

    plan = replay_vision.request_plan(service.settings)
    assert [call["label"] for call in sent] == [label for label, _ in plan]
    total = Decimal("0")
    for call, (label, images) in zip(sent, plan, strict=True):
        assert len(_prompt(call).encode("utf-8")) <= replay_vision.PROMPT_BYTES_CEILING
        sent_images = sum(b["type"] == "image" for b in call["user_content"])
        assert sent_images <= images
        actual = anthropic_llm.estimate_structured_request(
            model=call["model"],
            max_tokens=call["max_tokens"],
            system=call["system"],
            user_content=call["user_content"],
            output_schema=anthropic.transform_schema(call["schema"]),
            cache_ttl=None,
        ).cost_usd
        assert actual <= replay_vision.request_ceiling_usd(service.settings, label, images)
        total += actual
    assert total <= replay_vision.item_ceiling_usd(service.settings)


# --- Claude-only settings ---------------------------------------------------


@pytest.mark.asyncio
async def test_claude_frame_count_reaches_extraction_only_for_claude(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    service = _claude_service(tmp_path, anthropic_vision_frame_count=8)
    _a, sent, counts = await _drive(monkeypatch, service)
    assert counts == [8]
    assert sum(b["type"] == "image" for b in sent[0]["user_content"]) == 2

    ollama = _claude_service(tmp_path, anthropic_vision_frame_count=8)
    ollama.settings = ollama.settings.model_copy(update={"source_vision_provider": "ollama"})
    assert ollama._assessment_frame_count() is None


@pytest.mark.asyncio
async def test_second_pass_only_on_contradiction_when_set(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    _a, default, _c = await _drive(monkeypatch, _claude_service(tmp_path))
    assert [c["label"] for c in default].count("vision") == 2

    service = _claude_service(tmp_path, anthropic_vision_reassess_only_when_contradicted=True)
    _a, honest, _c = await _drive(monkeypatch, service)
    assert [c["label"] for c in honest].count("vision") == 1

    def contradicted(label: str, index: int) -> dict[str, Any]:
        reply = _reply(label, index)
        if label == "vision" and index == 0:
            reply["summary"] = "Players exchanging shots in a tennis rally."
        return reply

    _a, again, _c = await _drive(monkeypatch, service, replies=contradicted)
    assert [c["label"] for c in again].count("vision") == 2


def test_ollama_ignores_claude_only_settings(tmp_path) -> None:
    service = _claude_service(
        tmp_path,
        anthropic_vision_reassess_only_when_contradicted=True,
        anthropic_vision_contact_sheet_wording=True,
    )
    service.settings = service.settings.model_copy(update={"source_vision_provider": "ollama"})
    honest = _visual_assessment(shot_exchange_visible=False, summary="Players on court.")
    assert service._assessment_needs_second_pass(honest) is True
    assert service._contact_sheet_wording() == ""


@pytest.mark.asyncio
async def test_prompts_are_unchanged_with_every_setting_off(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    _a, off, _c = await _drive(monkeypatch, _claude_service(tmp_path))
    service = _claude_service(
        tmp_path,
        anthropic_vision_contact_sheet_wording=True,
        source_vision_admit_edit_formats=True,
    )
    _a, on, _c = await _drive(monkeypatch, service)

    main_off, main_on = _prompt(off[0]), _prompt(on[0])
    assert "not a split-screen edit" not in main_off
    assert "Edited tennis formats are acceptable" not in main_off
    assert service._contact_sheet_wording() in main_on
    assert service._edit_format_wording() in main_on
    assert main_on.replace(service._contact_sheet_wording(), "").replace(
        service._edit_format_wording(), ""
    ) == main_off
    framing_off = _prompt(next(c for c in off if c["label"] == "framing"))
    framing_on = _prompt(next(c for c in on if c["label"] == "framing"))
    assert framing_on.replace(service._contact_sheet_wording(), "") == framing_off


# --- swallowed confirmation failures ----------------------------------------


@pytest.mark.asyncio
async def test_failed_framing_confirmation_is_recorded_not_applied(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    def contradictory_framing(label: str, index: int) -> dict[str, Any]:
        reply = _reply(label, index)
        if label == "framing":
            reply["natural_proportions"] = False
        return reply

    service = _claude_service(tmp_path)
    assessment, _sent, _c = await _drive(monkeypatch, service, replies=contradictory_framing)

    # The verdict is what it was before: the borderline score is not raised.
    assert assessment.vertical_fit_score == THRESHOLD - 1
    assert service.drain_confirmation_failures() == [
        "framing confirmation failed validation (value_error)"
    ]
    assert service.drain_confirmation_failures() == []


@pytest.mark.asyncio
async def test_confirmation_failures_reach_the_candidate_log(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from test_media_analysis import _PreviewDownloader, _preview_settings

    service = SourceMediaAnalysisService(
        settings=_preview_settings(tmp_path).model_copy(update={"source_preview_enabled": False}),
        downloader=_PreviewDownloader(tmp_path),
    )

    async def analyze(*_args: object, **_kwargs: object) -> SourceMediaAnalysis:
        try:
            media_analysis_module.FramingConfirmation.model_validate(
                {
                    "natural_proportions": False,
                    "safe_with_contain_letterboxing": True,
                    "tight_crop_zoom_or_distortion": False,
                    "evidence_text": "x",
                }
            )
        except ValidationError as exc:
            service._note_confirmation_failure("framing", exc)
        return _analysis(active_point=True)

    monkeypatch.setattr(service, "analyze_file", analyze)
    result = await service.analyze_candidates_detailed([_long_source()])
    await service.aclose()

    assert any(
        line == "Vision framing confirmation failed validation (value_error) "
        "for longpreview; judged without it."
        for line in result.logs
    )
    assert len(result.accepted) == 1


def test_borderline_framing_check_covers_admitted_edits_only_when_on() -> None:
    borderline = _tribute(vertical_fit_score=THRESHOLD - 1)
    assert _gate()._assessment_needs_framing_confirmation(borderline) is False
    assert _edit_gate()._assessment_needs_framing_confirmation(borderline) is True
    assert (
        _edit_gate()._assessment_needs_framing_confirmation(
            borderline.model_copy(update={"content_type": "graphics"})
        )
        is False
    )
    # The live-point trigger is unchanged.
    live = _visual_assessment(vertical_fit_score=THRESHOLD - 1)
    assert _gate()._assessment_needs_framing_confirmation(live) is True
