"""Pin how whole-word grounding treats lowercase combined hashtags.

Before the whole-word change, grounding searched compacted text for substrings,
so "#alcarazsinner" grounded both players. It no longer grounds either. These
tests record the current behaviour; they do not assert it is desirable.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

import graph as pipeline_graph
from config import Settings
from models import (
    CreativeBrief,
    OptimizedMetadata,
    PipelineState,
    Platform,
    RenderedAsset,
    RenderProvider,
    SourceVideoAsset,
    VideoEditClip,
)


def test_lowercase_combined_hashtag_grounds_no_player() -> None:
    assert pipeline_graph._grounded_entities("What a rally #alcarazsinner") == set()


def test_camel_case_combined_hashtag_still_grounds_both() -> None:
    assert pipeline_graph._grounded_entities("What a rally #AlcarazSinner") == {"alcaraz", "sinner"}


def _run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, transcript: str, reply: dict) -> dict:
    source = SourceVideoAsset(
        platform=Platform.TIKTOK,
        origin_account="some_account",
        video_url="https://cdn.example.com/source.mp4",
        view_count=1_000,
        comment_count=10,
        save_count=10,
        audio_id="sound-1",
        raw_transcript=transcript,
    )
    state = PipelineState(
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        target_accounts=["example_creator_i"],
        scouted_videos=[source],
        active_brief=CreativeBrief(
            source=source,
            hook_text="Long rally",
            clips=[VideoEditClip(start_time=0, end_time=30, overlay_text=None)],
            fact_checks=[],
        ),
        render_output=RenderedAsset(
            provider=RenderProvider.REMOTION,
            render_id="render-combined",
            output_path="runs/render-combined/video.mp4",
            content_sha256="a" * 64,
        ),
    )

    class Llm:
        async def ainvoke(self, _prompt: object) -> OptimizedMetadata:
            return OptimizedMetadata(platform=Platform.YOUTUBE_SHORTS, **reply)

    monkeypatch.setattr(pipeline_graph, "create_structured_llm", lambda *_a, **_k: Llm())
    monkeypatch.setattr(
        pipeline_graph,
        "get_settings",
        lambda: Settings(
            mock_mode=True, mock_optimizer=False, llm_provider="ollama",
            audit_enabled=False, audit_runs_dir=tmp_path, _env_file=None,
        ),
    )
    update = asyncio.run(pipeline_graph.optimize_node(state))
    return {
        "metadata": update["optimized_metadata"]["youtube_shorts"],
        "log": update["logs"][-1],
    }


def test_source_with_only_a_lowercase_combined_hashtag_names_no_player(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Input side: the players are dropped, so naming them fails grounding."""

    result = _run(
        monkeypatch,
        tmp_path,
        "Unreal exchange #alcarazsinner",
        {
            "title": "Alcaraz and Sinner rally 🔥",
            "caption": "Alcaraz and Sinner trade shots.\nA long exchange.",
            "tags": ["alcaraz sinner"],
            "hashtags": ["#Alcaraz", "#Sinner"],
        },
    )
    assert "replaced ungrounded" in result["log"]
    assert "#Alcaraz" not in result["metadata"]["hashtags"]
    assert "#Sinner" not in result["metadata"]["hashtags"]


def test_model_written_lowercase_combined_hashtag_is_published(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Output side: the grounding check cannot see names inside it either."""

    result = _run(
        monkeypatch,
        tmp_path,
        "Alcaraz wins a long rally.",
        {
            "title": "Alcaraz long rally win 🔥",
            "caption": "Alcaraz wins a long rally.\nPatience pays off.",
            "tags": ["alcaraz"],
            "hashtags": ["#djokovicnadal"],
        },
    )
    assert "replaced ungrounded" not in result["log"]
    assert "#djokovicnadal" in result["metadata"]["hashtags"]
