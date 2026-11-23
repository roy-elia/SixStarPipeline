"""Claude vision gate: outcomes map onto the Ollama path without new verdicts.

Every Claude call is faked; nothing here reaches the network.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from pydantic import BaseModel, Field, ValidationError

from services import anthropic_llm
from services.anthropic_errors import AnthropicCallFailed
from services.api_spend import ApiBudgetExhausted
from services.discovery_diagnostics import classify_discovery_failure_logs
from services.media_analysis import (
    FramingConfirmation,
    SourceMediaAnalysisService,
    VisionAssessmentUnavailable,
    VisionRefusal,
)
from services.media_analysis_cache import SourceRejectionCache
from test_media_analysis import _long_source, _preview_settings, _PreviewDownloader


class Verdict(BaseModel):
    tennis_action_visible: bool


def _service(tmp_path, **updates: Any) -> SourceMediaAnalysisService:
    settings = _preview_settings(tmp_path).model_copy(
        update={
            "source_vision_provider": "anthropic",
            "source_vision_required": True,
            "anthropic_spend_ledger_path": tmp_path / "runs" / "api_spend.sqlite",
            **updates,
        }
    )
    return SourceMediaAnalysisService(settings=settings, downloader=_PreviewDownloader(tmp_path))


def _fake_call(outcome: Any, calls: list[dict[str, Any]]):
    async def fake(**kwargs: Any) -> Any:
        calls.append(kwargs)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    return fake


@pytest.mark.asyncio
async def test_claude_vision_request_shape(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        anthropic_llm,
        "call_claude_structured",
        _fake_call(
            anthropic_llm.ClaudeResult(
                parsed={"tennis_action_visible": True},
                text="",
                model="claude-haiku-5-5",
                stop_reason="end_turn",
                cost_usd=Decimal("0.001"),
                input_tokens=1,
                output_tokens=1,
                cache_creation_input_tokens=0,
                cache_read_input_tokens=0,
            ),
            calls,
        ),
    )
    service = _service(tmp_path)
    verdict = await service._request_structured_vision(
        Verdict, prompt="Assess.", images=["AAAA", "BBBB"], num_predict=120, response_label="test"
    )
    await service.aclose()

    assert verdict == Verdict(tennis_action_visible=True)
    call = calls[0]
    assert call["model"] == "claude-haiku-5-5"
    assert call["effort"] == "low"
    assert call["max_tokens"] == 2000
    assert call["system"] is None
    content = call["user_content"]
    assert [block["type"] for block in content] == ["image", "image", "text"]
    assert content[0]["source"] == {"type": "base64", "media_type": "image/jpeg", "data": "AAAA"}
    assert content[-1]["text"] == "Assess."


@pytest.mark.asyncio
async def test_exhausted_budget_is_unavailable_not_rejected(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setattr(
        anthropic_llm,
        "call_claude_structured",
        _fake_call(ApiBudgetExhausted("monthly", Decimal("0.01"), Decimal("0")), []),
    )
    service = _service(tmp_path)
    with pytest.raises(VisionAssessmentUnavailable) as unavailable:
        await service._request_structured_vision(
            Verdict, prompt="Assess.", images=["AAAA"], num_predict=120, response_label="test"
        )
    await service.aclose()
    assert unavailable.value.reason == "api_budget_exhausted"
    assert unavailable.value.stops_cycle


@pytest.mark.asyncio
async def test_refusal_fails_the_window_closed_with_its_category(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setattr(
        anthropic_llm,
        "call_claude_structured",
        _fake_call(AnthropicCallFailed("refusal", category="general_harms"), []),
    )
    service = _service(tmp_path)
    with pytest.raises(VisionRefusal) as refusal:
        await service._request_structured_vision(
            Verdict, prompt="Assess.", images=["AAAA"], num_predict=120, response_label="test"
        )
    await service.aclose()
    assert refusal.value.category == "general_harms"
    assert "general_harms" in str(refusal.value)
    # Not a ValueError, so no confirmation step can swallow it as "no answer".
    assert not isinstance(refusal.value, ValueError)


@pytest.mark.asyncio
async def test_truncated_output_behaves_like_malformed_ollama_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setattr(
        anthropic_llm,
        "call_claude_structured",
        _fake_call(AnthropicCallFailed("max_tokens", raw_output='{"tennis_action_visible": true}'), []),
    )
    service = _service(tmp_path)
    with pytest.raises(ValidationError):
        await service._request_structured_vision(
            Verdict, prompt="Assess.", images=["AAAA"], num_predict=120, response_label="test"
        )
    await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("stops_cycle", [True, False])
async def test_unavailable_vision_records_no_rejection_or_verdict(
    monkeypatch: pytest.MonkeyPatch, tmp_path, stops_cycle: bool
) -> None:
    service = _service(tmp_path, source_preview_enabled=False)
    recorded: list[tuple[object, str]] = []
    monkeypatch.setattr(
        service,
        "_record_negative_verdict",
        lambda video, reason: recorded.append((video, reason)),
    )

    async def fake_analyze(*_args: object, **_kwargs: object) -> object:
        raise VisionAssessmentUnavailable(
            "api_budget_exhausted", "monthly", stops_cycle=stops_cycle
        )

    monkeypatch.setattr(service, "analyze_file", fake_analyze)
    result = await service.analyze_candidates_detailed([_long_source()])
    await service.aclose()

    assert result.rejected == () or list(result.rejected) == []
    assert recorded == []
    assert SourceRejectionCache(service.settings).is_rejected(_long_source()) is False
    assert any("vision assessment is unavailable" in line.lower() for line in result.logs)
    assert "vision_unavailable" in classify_discovery_failure_logs(list(result.logs))


@pytest.mark.asyncio
async def test_ollama_vision_path_is_unchanged(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    service = _service(tmp_path, source_vision_provider="ollama")
    sent: list[dict[str, Any]] = []

    class Response:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {"message": {"content": '{"tennis_action_visible": false}'}}

    async def fake_chat(payload: dict[str, Any]) -> Response:
        sent.append(payload)
        return Response()

    def forbidden(**_kwargs: Any) -> None:
        raise AssertionError("the Ollama provider must not call Claude")

    monkeypatch.setattr(service, "_request_ollama_chat", fake_chat)
    monkeypatch.setattr(anthropic_llm, "call_claude_structured", forbidden)
    verdict = await service._request_structured_vision(
        Verdict, prompt="Assess.", images=["AAAA"], num_predict=120, response_label="test"
    )
    await service.aclose()
    assert verdict == Verdict(tennis_action_visible=False)
    assert sent[0]["model"] == service.settings.source_vision_model


def _result(parsed: dict[str, Any]) -> anthropic_llm.ClaudeResult:
    return anthropic_llm.ClaudeResult(
        parsed=parsed,
        text="",
        model="claude-haiku-5-5",
        stop_reason="end_turn",
        cost_usd=Decimal("0.001"),
        input_tokens=1,
        output_tokens=1,
        cache_creation_input_tokens=0,
        cache_read_input_tokens=0,
    )


@pytest.mark.asyncio
async def test_overlong_free_text_is_cut_to_its_limit_not_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    # Structured outputs cannot enforce maxLength, and the 2026-10-17 replay saw
    # Claude overrun summary (501-526 of 500) and evidence_text (204-259 of 200).
    # Each overrun failed the whole window although every judgment was valid.
    reply = {
        "natural_proportions": True,
        "safe_with_contain_letterboxing": True,
        "tight_crop_zoom_or_distortion": False,
        "evidence_text": "Full court lines and players at natural proportions. " * 5,
    }
    monkeypatch.setattr(anthropic_llm, "call_claude_structured", _fake_call(_result(reply), []))
    service = _service(tmp_path)
    confirmation = await service._request_structured_vision(
        FramingConfirmation, prompt="Frame.", images=["AAAA"], num_predict=300, response_label="framing"
    )
    await service.aclose()

    assert confirmation.evidence_text == reply["evidence_text"][:200].strip()
    assert confirmation.natural_proportions is True
    assert confirmation.safe_with_contain_letterboxing is True
    assert confirmation.tight_crop_zoom_or_distortion is False


@pytest.mark.asyncio
async def test_only_text_length_is_repaired(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    # A contradictory verdict still fails, even when its text was also too long.
    reply = {
        "natural_proportions": False,
        "safe_with_contain_letterboxing": True,
        "tight_crop_zoom_or_distortion": False,
        "evidence_text": "x" * 260,
    }
    monkeypatch.setattr(anthropic_llm, "call_claude_structured", _fake_call(_result(reply), []))
    service = _service(tmp_path)
    with pytest.raises(ValidationError):
        await service._request_structured_vision(
            FramingConfirmation, prompt="Frame.", images=["AAAA"], num_predict=300, response_label="framing"
        )
    await service.aclose()


@pytest.mark.asyncio
async def test_out_of_range_score_still_fails(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    class Scored(BaseModel):
        score: int = Field(..., ge=0, le=10)
        note: str = Field(..., max_length=10)

    monkeypatch.setattr(
        anthropic_llm,
        "call_claude_structured",
        _fake_call(_result({"score": 11, "note": "fine"}), []),
    )
    service = _service(tmp_path)
    with pytest.raises(ValidationError):
        await service._request_structured_vision(
            Scored, prompt="Score.", images=["AAAA"], num_predict=120, response_label="test"
        )
    await service.aclose()
