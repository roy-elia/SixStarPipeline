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
        "GTA 6 gameplay: Lucia leads a police chase and lands a motorcycle jump.",
        "Lucia police chase jump",
        False,
        [
            {
                "title": "Lucia lands motorcycle jump 🔥",
                "caption": "Lucia leads a police chase.\nThe motorcycle jump comes last.",
                "tags": ["lucia", "gta 6 gameplay"],
                "hashtags": ["#Lucia", "#gta6", "#shorts"],
            }
        ],
    ),
    (
        "youtube_questions_and_one_line",
        Platform.YOUTUBE_SHORTS,
        "Lucia and Jason run from the cops in a long GTA 6 chase through Vice City.",
        "Lucia Jason chase",
        False,
        [
            {
                "title": "Can anyone escape this Lucia chase? 😱😱",
                "caption": "Who gets away? Lucia and Jason run from the cops. Watch the end.",
                "tags": ["clip", "game", "lucia jason chase", "gta 6"],
                "hashtags": ["#a", "#b", "#c", "#d", "#e", "#f", "#g", "#gta6"],
            }
        ],
    ),
    (
        "youtube_long_title_three_lines",
        Platform.YOUTUBE_SHORTS,
        "Jason drifts a sports car through traffic in GTA 6 gameplay.",
        "Jason drift through traffic",
        False,
        [
            {
                "title": "Jason drifts an incredible sports car through rush hour traffic in GTA 6 today",
                "caption": "Jason finds the gap.\nThe drift holds.\nTraffic parts.",
                "tags": ["jason drift", "gta 6 drift"],
                "hashtags": ["#Jason"],
            }
        ],
    ),
    (
        "youtube_ungrounded_falls_back",
        Platform.YOUTUBE_SHORTS,
        "Lucia wins a long GTA 6 street race.",
        "Lucia street race",
        False,
        [
            {
                "title": "Jason street race magic 🔥",
                "caption": "Jason in Vice City.\nClassic driving.",
                "tags": ["jason"],
                "hashtags": ["#Jason", "#shorts"],
            },
            {
                "title": "Jason street race again 🔥",
                "caption": "Jason again.\nStill Jason.",
                "tags": ["jason"],
                "hashtags": ["#Jason"],
            },
        ],
    ),
    (
        "youtube_question_line",
        Platform.YOUTUBE_SHORTS,
        "GTA 6 gameplay: Lucia leads a police chase and lands a motorcycle jump.",
        "Lucia police chase jump",
        False,
        [
            {
                "title": "Lucia police chase jump 🔥",
                "caption": "Lucia leads the chase.\nCan you believe that?\nThe jump seals it.",
                "tags": ["lucia"],
                "hashtags": ["#Lucia", "#gta6"],
            }
        ],
    ),
    (
        "youtube_one_line_caption",
        Platform.YOUTUBE_SHORTS,
        "GTA 6 gameplay: Lucia leads a police chase and lands a motorcycle jump.",
        "Lucia police chase jump",
        False,
        [
            {
                "title": "Lucia sends it 🔥",
                "caption": "Lucia leads the chase. She lands the motorcycle jump.",
                "tags": [],
                "hashtags": [],
            }
        ],
    ),
    (
        "youtube_mock_optimizer",
        Platform.YOUTUBE_SHORTS,
        "GTA 6 gameplay: Lucia leads a police chase and lands a motorcycle jump.",
        "Lucia police chase jump",
        True,
        [],
    ),
    (
        "tiktok_local",
        Platform.TIKTOK,
        "GTA 6 gameplay: Lucia leads a police chase and lands a motorcycle jump.",
        "Lucia police chase jump",
        False,
        [
            {
                "title": "Lucia police chase jump? 🔥",
                "caption": "Lucia lands the jump. Did you see that?\nSecond line.",
                "tags": ["lucia"],
                "hashtags": ["#Lucia", "#gta6"],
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
