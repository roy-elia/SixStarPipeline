"""optimize_node uses the Claude writer for YouTube Shorts only, behind a switch."""

from __future__ import annotations

from pathlib import Path

import pytest

import graph as pipeline_graph
from config import Settings
from metadata_engine import writer as engine_writer
from metadata_engine.writer import WriteOutcome, WrittenMetadata
from services.youtube_metadata_rules import youtube_rules
from models import (
    CreativeBrief,
    OptimizedMetadata,
    PipelineRoute,
    PipelineState,
    Platform,
    RenderedAsset,
    RenderProvider,
    SourceVideoAsset,
    VideoEditClip,
)

CLAUDE_DRAFT = WrittenMetadata(
    title="Alcaraz rips return winner 🔥",
    description="Alcaraz steps inside the baseline and rips the return.\nThe footwork sets it up.",
    hashtags=["#tennis", "#Alcaraz", "#shorts"],
    tags=["alcaraz", "tennis highlights", "return winner"],
)


def _state(destination: Platform) -> PipelineState:
    source = SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account="example_creator_i",
        video_url="https://cdn.example.com/source.mp4",
        view_count=100_000,
        comment_count=2_000,
        save_count=3_000,
        audio_id="sound-1",
        raw_transcript="Alcaraz steps inside the baseline and rips a return winner.",
    )
    brief = CreativeBrief(
        source=source,
        hook_text="Alcaraz return winner",
        clips=[VideoEditClip(start_time=0, end_time=30, overlay_text=None)],
        fact_checks=[],
    )
    return PipelineState(
        source_platform=(
            Platform.YOUTUBE_SHORTS if destination == Platform.TIKTOK else Platform.TIKTOK
        ),
        destination_platform=destination,
        target_accounts=["example_creator_i"],
        scouted_videos=[source],
        active_brief=brief,
        render_output=RenderedAsset(
            provider=RenderProvider.REMOTION,
            render_id="render-claude-writer",
            output_path="runs/render-claude-writer/video.mp4",
            content_sha256="c" * 64,
        ),
    )


class LocalLlm:
    def __init__(self) -> None:
        self.calls = 0

    async def ainvoke(self, _prompt: object) -> OptimizedMetadata:
        self.calls += 1
        return OptimizedMetadata(
            platform=Platform.YOUTUBE_SHORTS,
            title="Alcaraz takes over this point 🔥",
            caption="Alcaraz controls the rally.\nThe full point shows the change in timing.",
            tags=["Alcaraz", "tennis rally"],
            hashtags=["#Alcaraz", "#tennis"],
        )


@pytest.fixture
def local_llm(monkeypatch: pytest.MonkeyPatch) -> LocalLlm:
    llm = LocalLlm()
    monkeypatch.setattr(pipeline_graph, "create_structured_llm", lambda *_a, **_k: llm)
    return llm


def _settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, backend: str) -> None:
    monkeypatch.setattr(
        pipeline_graph,
        "get_settings",
        lambda: Settings(
            mock_mode=True,
            mock_optimizer=False,
            llm_provider="ollama",
            audit_enabled=False,
            audit_runs_dir=tmp_path,
            metadata_writer_claude_routes="tiktok_to_youtube" if backend == "claude" else "",
            metadata_engine_config_path=tmp_path / "sources.yaml",
            _env_file=None,
        ),
    )


@pytest.mark.asyncio
async def test_claude_draft_is_used_and_passes_the_pipeline_rules(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, local_llm: LocalLlm
) -> None:
    _settings(monkeypatch, tmp_path, "claude")
    seen: dict[str, object] = {}

    async def fake_write(config, context, *, settings, house_rules, extra_validator):
        seen["context"] = context
        seen["house_rules"] = house_rules
        # The real pipeline grounding and platform rules accept this draft.
        seen["validator"] = extra_validator(CLAUDE_DRAFT)
        return WriteOutcome(metadata=CLAUDE_DRAFT, attempts=1)

    monkeypatch.setattr(engine_writer, "write_with_fallback", fake_write)

    update = await pipeline_graph.optimize_node(_state(Platform.YOUTUBE_SHORTS))
    metadata = OptimizedMetadata.model_validate(update["optimized_metadata"]["youtube_shorts"])

    assert local_llm.calls == 0
    assert seen["validator"] == []
    assert seen["context"].players == ["alcaraz"]
    assert seen["context"].date is None
    assert seen["house_rules"] == youtube_rules(None).writer_text()
    assert metadata.title == "Alcaraz rips return winner 🔥"
    assert "Claude metadata writer" in update["logs"][-1]


@pytest.mark.asyncio
async def test_validator_reports_pipeline_rule_failures(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, local_llm: LocalLlm
) -> None:
    _settings(monkeypatch, tmp_path, "claude")
    errors: list[str] = []

    async def fake_write(config, context, *, settings, house_rules, extra_validator):
        errors.extend(
            extra_validator(
                WrittenMetadata(
                    title="Djokovic wins it?",
                    description="One line only",
                    hashtags=["#tennis"],
                    tags=[],
                )
            )
        )
        return WriteOutcome(metadata=None, fallback_reason="invalid_output", attempts=2)

    monkeypatch.setattr(engine_writer, "write_with_fallback", fake_write)
    update = await pipeline_graph.optimize_node(_state(Platform.YOUTUBE_SHORTS))

    assert errors and all(error.startswith("grounding check failed") for error in errors)
    assert local_llm.calls == 1
    assert "fell back to the local model (invalid_output)" in update["logs"][-1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("backend", "destination"),
    [("local", Platform.YOUTUBE_SHORTS), ("claude", Platform.TIKTOK)],
)
async def test_writer_is_not_called_when_off_or_for_tiktok(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    local_llm: LocalLlm,
    backend: str,
    destination: Platform,
) -> None:
    _settings(monkeypatch, tmp_path, backend)

    async def must_not_run(*_args, **_kwargs):
        raise AssertionError("Claude writer must not run here")

    monkeypatch.setattr(engine_writer, "write_with_fallback", must_not_run)
    if destination == Platform.TIKTOK:
        original = local_llm.ainvoke

        async def tiktok_reply(prompt: object) -> OptimizedMetadata:
            reply = await original(prompt)
            return reply.model_copy(
                update={"platform": Platform.TIKTOK, "caption": "Alcaraz controls the rally."}
            )

        local_llm.ainvoke = tiktok_reply  # type: ignore[method-assign]
    update = await pipeline_graph.optimize_node(_state(destination))

    assert local_llm.calls == 1
    assert "Claude" not in update["logs"][-1]


@pytest.mark.parametrize(
    ("backend", "mock_optimizer", "expected"),
    [("claude", False, True), ("claude", True, False), ("local", False, False)],
)
def test_claude_writer_makes_the_vm_unit_load_the_key(
    backend: str, mock_optimizer: bool, expected: bool
) -> None:
    """The writer is a billed Claude call: the VM unit must load the credential
    and the scheduler must hold a run's budget for it."""

    from services.systemd_unit import unit_needs

    settings = Settings(
        llm_provider="ollama",
        source_vision_provider="ollama",
        mock_optimizer=mock_optimizer,
        metadata_writer_claude_routes="tiktok_to_youtube" if backend == "claude" else "",
        _env_file=None,
    )
    assert settings.uses_anthropic_api() is expected
    assert unit_needs(settings).anthropic is expected


def test_claude_writer_routes_parse_from_a_comma_list() -> None:
    settings = Settings(metadata_writer_claude_routes=" tiktok_to_youtube, ", _env_file=None)

    assert settings.metadata_writer_claude_routes == frozenset({PipelineRoute.TIKTOK_TO_YOUTUBE})
    assert Settings(_env_file=None).metadata_writer_claude_routes == frozenset()


def test_claude_writer_refuses_a_route_that_publishes_to_tiktok() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="youtube_to_tiktok publishes to TikTok"):
        Settings(metadata_writer_claude_routes="youtube_to_tiktok", _env_file=None)


@pytest.mark.parametrize(
    ("source", "destination", "routes", "expected"),
    [
        (Platform.TIKTOK, Platform.YOUTUBE_SHORTS, "tiktok_to_youtube", True),
        (Platform.TIKTOK, Platform.YOUTUBE_SHORTS, "", False),
        (Platform.YOUTUBE_SHORTS, Platform.TIKTOK, "tiktok_to_youtube", False),
    ],
)
def test_claude_writer_follows_the_run_route(
    source: Platform, destination: Platform, routes: str, expected: bool
) -> None:
    settings = Settings(metadata_writer_claude_routes=routes, _env_file=None)
    state = _state(destination).model_copy(update={"source_platform": source})

    assert pipeline_graph._uses_claude_writer(state, settings) is expected
