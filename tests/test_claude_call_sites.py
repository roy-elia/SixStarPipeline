"""Strategist and optimizer on the Claude provider. LLMs are faked throughout."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

import agents.strategist as strategist
from agents.strategist import StrategistDirection
import graph as pipeline_graph
from config import Settings
from models import (
    CreativeBrief,
    OptimizedMetadata,
    PipelineStage,
    PipelineState,
    Platform,
    RenderedAsset,
    RenderProvider,
    SourceVideoAsset,
    VideoEditClip,
)
from services.anthropic_errors import AnthropicCallFailed
from services.api_spend import ApiBudgetExhausted


def _source(account: str, transcript: str) -> SourceVideoAsset:
    return SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account=account,
        video_url=f"https://www.youtube.com/shorts/{account}",
        duration_seconds=36,
        view_count=100_000,
        comment_count=100,
        save_count=10,
        audio_id=account,
        raw_transcript=transcript,
    )


def _settings(tmp_path, provider: str = "anthropic", **updates: Any) -> Settings:
    return Settings(
        mock_mode=True,
        mock_strategist=False,
        mock_optimizer=False,
        llm_provider=provider,
        audit_enabled=False,
        audit_runs_dir=tmp_path,
        anthropic_spend_ledger_path=tmp_path / "api_spend.sqlite",
        _env_file=None,
        **updates,
    )


class Capture:
    def __init__(self, outcomes: list[Any]) -> None:
        self.outcomes = outcomes
        self.prompts: list[Any] = []
        self.created: list[dict[str, Any]] = []

    def factory(self, *_args: Any, **kwargs: Any) -> "Capture":
        self.created.append(kwargs)
        return self

    async def ainvoke(self, prompt: Any) -> Any:
        self.prompts.append(prompt)
        outcome = self.outcomes[min(len(self.prompts), len(self.outcomes)) - 1]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


async def _strategist_messages(monkeypatch, tmp_path, source, provider="anthropic"):
    capture = Capture([StrategistDirection(hook_text="Alcaraz rally")])
    monkeypatch.setattr(strategist, "create_structured_llm", capture.factory)
    monkeypatch.setattr(strategist, "get_settings", lambda: _settings(tmp_path, provider))
    state = PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        target_accounts=[source.origin_account],
        scouted_videos=[source],
    )
    await strategist.run_strategist(state)
    return capture.prompts[0]


@pytest.mark.asyncio
async def test_strategist_system_prompt_is_byte_stable_on_claude(monkeypatch, tmp_path) -> None:
    first = await _strategist_messages(
        monkeypatch, tmp_path, _source("example_creator_b", "Alcaraz drop shot rally")
    )
    second = await _strategist_messages(
        monkeypatch, tmp_path, _source("example_creator_j", "Sinner backhand down the line")
    )
    assert first[0][0] == second[0][0] == "system"
    assert first[0][1] == second[0][1]
    assert first[-1][0] == "human"
    assert "example_creator_b" in first[-1][1] and "example_creator_j" in second[-1][1]
    assert "highlight control" in first[-1][1]
    for messages in (first, second):
        assert "Return a single JSON object" not in str(messages)
        assert "reasoning" not in str(messages).lower()


@pytest.mark.asyncio
async def test_strategist_ollama_prompt_keeps_its_schema_block(monkeypatch, tmp_path) -> None:
    messages = await _strategist_messages(
        monkeypatch, tmp_path, _source("example_creator_b", "Alcaraz drop shot rally"), provider="ollama"
    )
    assert "Return a single JSON object" in messages[0][1]
    assert "highlight control" in messages[0][1]


@pytest.mark.asyncio
async def test_strategist_budget_block_stops_the_run_with_a_typed_reason(
    monkeypatch, tmp_path
) -> None:
    capture = Capture([ApiBudgetExhausted("monthly", Decimal("0.09"), Decimal("0"))])
    monkeypatch.setattr(strategist, "create_structured_llm", capture.factory)
    monkeypatch.setattr(strategist, "get_settings", lambda: _settings(tmp_path))
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: _settings(tmp_path))
    source = _source("example_creator_b", "Alcaraz drop shot rally")
    state = PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        target_accounts=["example_creator_b"],
        scouted_videos=[source],
    )
    update = await pipeline_graph.strategy_node(state)
    assert update["current_stage"] == PipelineStage.FAILED.value
    assert "api_budget_exhausted" in update["logs"][-1]
    assert "active_brief" not in update
    routed = state.model_copy(update={"current_stage": PipelineStage.FAILED})
    assert pipeline_graph._route_after_strategy(routed) == "end"


def _optimizer_state(brief: CreativeBrief) -> PipelineState:
    return PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        target_accounts=[brief.source.origin_account],
        scouted_videos=[brief.source],
        active_brief=brief,
        render_output=RenderedAsset(
            provider=RenderProvider.REMOTION,
            render_id="render-claude",
            output_path="runs/render-claude/video.mp4",
            content_sha256="c" * 64,
        ),
    )


def _brief(account: str, transcript: str, hook: str) -> CreativeBrief:
    return CreativeBrief(
        source=_source(account, transcript),
        hook_text=hook,
        clips=[VideoEditClip(start_time=0, end_time=30, overlay_text=None)],
        fact_checks=[],
    )


GOOD = OptimizedMetadata(
    platform=Platform.TIKTOK,
    title="Alcaraz return winner",
    caption="Alcaraz plays the full point.",
    hashtags=["#Alcaraz", "#tennis"],
)


@pytest.mark.asyncio
async def test_optimizer_failed_first_attempt_gets_the_high_effort_retry(
    monkeypatch, tmp_path
) -> None:
    capture = Capture([AnthropicCallFailed("max_tokens"), GOOD])
    monkeypatch.setattr(pipeline_graph, "create_structured_llm", capture.factory)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: _settings(tmp_path))
    brief = _brief("example_creator_i", "Alcaraz rips a return winner.", "Alcaraz return winner")
    update = await pipeline_graph.optimize_node(_optimizer_state(brief))

    assert len(capture.prompts) == 2
    assert capture.created[0].get("repair", False) is False
    assert capture.created[1]["repair"] is True
    assert "could not be used" in str(capture.prompts[1][-1])
    metadata = OptimizedMetadata.model_validate(update["optimized_metadata"]["tiktok"])
    assert metadata.title.startswith("Alcaraz")


@pytest.mark.asyncio
async def test_optimizer_budget_block_uses_the_deterministic_fallback(
    monkeypatch, tmp_path
) -> None:
    capture = Capture([ApiBudgetExhausted("daily", Decimal("0.09"), Decimal("0.01"))])
    monkeypatch.setattr(pipeline_graph, "create_structured_llm", capture.factory)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: _settings(tmp_path))
    brief = _brief("example_creator_i", "Alcaraz rips a return winner.", "Alcaraz return winner")
    update = await pipeline_graph.optimize_node(_optimizer_state(brief))

    assert len(capture.prompts) == 1
    assert update["current_stage"] != PipelineStage.FAILED.value
    assert "tiktok" in update["optimized_metadata"]


@pytest.mark.asyncio
async def test_optimizer_system_prompt_is_byte_stable_on_claude(monkeypatch, tmp_path) -> None:
    systems = []
    for account, transcript, hook in (
        ("example_creator_i", "Alcaraz rips a return winner.", "Alcaraz return winner"),
        ("example_creator_j", "Sinner backhand down the line at Wimbledon.", "Sinner backhand"),
    ):
        capture = Capture([GOOD])
        monkeypatch.setattr(pipeline_graph, "create_structured_llm", capture.factory)
        monkeypatch.setattr(pipeline_graph, "get_settings", lambda: _settings(tmp_path))
        await pipeline_graph.optimize_node(_optimizer_state(_brief(account, transcript, hook)))
        prompt = capture.prompts[0]
        assert prompt[-1][0] == "human"
        assert "Return a single JSON object" not in str(prompt)
        systems.append(prompt[0][1])
    assert systems[0] == systems[1]


@pytest.mark.asyncio
async def test_strategist_refusal_stops_the_run_with_its_category(monkeypatch, tmp_path) -> None:
    capture = Capture([AnthropicCallFailed("refusal", category="general_harms")])
    monkeypatch.setattr(strategist, "create_structured_llm", capture.factory)
    monkeypatch.setattr(strategist, "get_settings", lambda: _settings(tmp_path))
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: _settings(tmp_path))
    recorded: list[Any] = []
    monkeypatch.setattr(
        pipeline_graph,
        "_audit_transition",
        lambda event, _state, _update, payload=None: recorded.append((event, payload)),
    )
    source = _source("example_creator_b", "Alcaraz drop shot rally")
    state = PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        target_accounts=["example_creator_b"],
        scouted_videos=[source],
    )
    update = await pipeline_graph.strategy_node(state)
    assert update["current_stage"] == PipelineStage.FAILED.value
    assert "claude_refusal" in update["logs"][-1]
    assert recorded == [
        ("strategy_blocked", {"reason": "claude_refusal", "refusal_category": "general_harms"})
    ]
