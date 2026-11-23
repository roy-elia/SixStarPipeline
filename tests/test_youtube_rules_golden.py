"""With every YouTube rule flag at its default, optimizer output is unchanged.

``optimizer_golden.json`` was captured from ``graph.optimize_node`` before the
rules were moved behind flags. Regenerate it only for a deliberate behaviour
change:

    .venv/bin/python -m tests.test_youtube_rules_golden
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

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

GOLDEN_PATH = Path(__file__).with_name("optimizer_golden.json")

# (name, destination, transcript, hook, mock_optimizer, local model replies)
CASES: list[tuple[str, Platform, str, str, bool, list[dict[str, Any]]]] = [
    (
        "youtube_clean",
        Platform.YOUTUBE_SHORTS,
        "Alcaraz steps inside the baseline and rips a return winner.",
        "Alcaraz return winner",
        False,
        [
            {
                "title": "Alcaraz rips return winner 🔥",
                "caption": "Alcaraz steps in and rips the return.\nThe footwork sets it up.",
                "tags": ["alcaraz", "tennis highlights"],
                "hashtags": ["#Alcaraz", "#tennis", "#shorts"],
            }
        ],
    ),
    (
        "youtube_questions_and_one_line",
        Platform.YOUTUBE_SHORTS,
        "Alcaraz and Sinner trade shots in a long rally at the US Open.",
        "Alcaraz Sinner rally",
        False,
        [
            {
                "title": "Can anyone return this Alcaraz shot? 😱😱",
                "caption": "Who wins this rally? Alcaraz and Sinner trade shots. Watch the end.",
                "tags": ["shot", "game", "alcaraz sinner rally", "tennis"],
                "hashtags": ["#a", "#b", "#c", "#d", "#e", "#f", "#g", "#tennis"],
            }
        ],
    ),
    (
        "youtube_long_title_three_lines",
        Platform.YOUTUBE_SHORTS,
        "Sinner hits a running forehand passing shot down the line.",
        "Sinner passing shot",
        False,
        [
            {
                "title": "Sinner hits an incredible running forehand passing shot down the line today",
                "caption": "Sinner runs it down.\nThe forehand goes down the line.\nCrowd erupts.",
                "tags": ["sinner forehand", "passing shot"],
                "hashtags": ["#Sinner"],
            }
        ],
    ),
    (
        "youtube_ungrounded_falls_back",
        Platform.YOUTUBE_SHORTS,
        "Alcaraz wins a long rally with a drop shot.",
        "Alcaraz drop shot",
        False,
        [
            {
                "title": "Federer drop shot magic 🔥",
                "caption": "Federer at Wimbledon.\nClassic touch.",
                "tags": ["federer"],
                "hashtags": ["#Federer", "#shorts"],
            },
            {
                "title": "Federer drop shot again 🔥",
                "caption": "Federer again.\nStill Federer.",
                "tags": ["federer"],
                "hashtags": ["#Federer"],
            },
        ],
    ),
    (
        "youtube_question_line",
        Platform.YOUTUBE_SHORTS,
        "Alcaraz steps inside the baseline and rips a return winner.",
        "Alcaraz return winner",
        False,
        [
            {
                "title": "Alcaraz return winner 🔥",
                "caption": "Alcaraz rips the return.\nCan you believe that?\nThe footwork sets it up.",
                "tags": ["alcaraz"],
                "hashtags": ["#Alcaraz", "#tennis"],
            }
        ],
    ),
    (
        "youtube_one_line_caption",
        Platform.YOUTUBE_SHORTS,
        "Alcaraz steps inside the baseline and rips a return winner.",
        "Alcaraz return winner",
        False,
        [
            {
                "title": "Alcaraz rips it 🔥",
                "caption": "Alcaraz steps in. He rips the return winner.",
                "tags": [],
                "hashtags": [],
            }
        ],
    ),
    (
        "youtube_mock_optimizer",
        Platform.YOUTUBE_SHORTS,
        "Alcaraz steps inside the baseline and rips a return winner.",
        "Alcaraz return winner",
        True,
        [],
    ),
    (
        "tiktok_local",
        Platform.TIKTOK,
        "Alcaraz steps inside the baseline and rips a return winner.",
        "Alcaraz return winner",
        False,
        [
            {
                "title": "Alcaraz return winner? 🔥",
                "caption": "Alcaraz rips the return. Did you see that?\nSecond line.",
                "tags": ["alcaraz"],
                "hashtags": ["#Alcaraz", "#tennis"],
            }
        ],
    ),
]


class ScriptedLlm:
    def __init__(self, destination: Platform, replies: list[dict[str, Any]]) -> None:
        self.destination = destination
        self.replies = list(replies)

    async def ainvoke(self, _prompt: object) -> OptimizedMetadata:
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        return OptimizedMetadata(platform=self.destination, **reply)


def _state(destination: Platform, transcript: str, hook: str) -> PipelineState:
    source = SourceVideoAsset(
        platform=Platform.TIKTOK if destination == Platform.YOUTUBE_SHORTS else Platform.YOUTUBE_SHORTS,
        origin_account="example_creator_i",
        video_url="https://cdn.example.com/source.mp4",
        view_count=100_000,
        comment_count=2_000,
        save_count=3_000,
        audio_id="sound-1",
        raw_transcript=transcript,
    )
    brief = CreativeBrief(
        source=source,
        hook_text=hook,
        clips=[VideoEditClip(start_time=0, end_time=30, overlay_text=None)],
        fact_checks=[],
    )
    return PipelineState(
        source_platform=source.platform,
        destination_platform=destination,
        target_accounts=["example_creator_i"],
        scouted_videos=[source],
        active_brief=brief,
        render_output=RenderedAsset(
            provider=RenderProvider.REMOTION,
            render_id="render-golden",
            output_path="runs/render-golden/video.mp4",
            content_sha256="d" * 64,
        ),
    )


def run_cases(monkeypatch: Any, tmp_path: Path) -> dict[str, Any]:
    results: dict[str, Any] = {}
    for name, destination, transcript, hook, mock, replies in CASES:
        llm = ScriptedLlm(destination, replies)
        monkeypatch.setattr(pipeline_graph, "create_structured_llm", lambda *_a, _llm=llm, **_k: _llm)
        monkeypatch.setattr(
            pipeline_graph,
            "get_settings",
            lambda _mock=mock: Settings(
                mock_mode=True,
                mock_optimizer=_mock,
                llm_provider="ollama",
                audit_enabled=False,
                audit_runs_dir=tmp_path,
                _env_file=None,
            ),
        )
        update = asyncio.run(pipeline_graph.optimize_node(_state(destination, transcript, hook)))
        results[name] = {
            "metadata": update["optimized_metadata"][destination.value],
            "log": update["logs"][-1],
        }
    return results


def test_default_rule_flags_reproduce_pre_change_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    expected = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
    assert run_cases(monkeypatch, tmp_path) == expected


if __name__ == "__main__":
    import tempfile

    patch = pytest.MonkeyPatch()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            captured = run_cases(patch, Path(tmp))
    finally:
        patch.undo()
    GOLDEN_PATH.write_text(json.dumps(captured, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {GOLDEN_PATH}")
