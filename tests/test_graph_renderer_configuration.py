"""Regression tests for renderer configuration passed through the graph."""

from __future__ import annotations

import os

import pytest

import graph as pipeline_graph
from config import Settings
from models import (
    CreativeBrief,
    PipelineState,
    Platform,
    RenderProvider,
    RenderedAsset,
    SourceVideoAsset,
    VideoEditClip,
)


def _brief() -> CreativeBrief:
    source = SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account="example_creator_b",
        video_url="https://www.youtube.com/shorts/example123",
        source_id="example123",
        view_count=100,
        comment_count=10,
        save_count=5,
        audio_id="audio-1",
        raw_transcript="A complete tennis rally ends with a passing shot winner.",
    )
    return CreativeBrief(
        source=source,
        hook_text="A complete rally ends in a passing shot winner",
        clips=[VideoEditClip(start_time=0, end_time=30, overlay_text=None)],
        fact_checks=[],
    )


@pytest.mark.asyncio
async def test_render_node_bridges_settings_mock_mode_to_renderer(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    observed: list[str | None] = []
    observed_ledger: list[object] = []

    class FakeVideoRenderService:
        def __init__(self, *, settings: Settings) -> None:
            self.settings = settings

        async def __aenter__(self) -> "FakeVideoRenderService":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def render_video(self, brief: CreativeBrief, **_kwargs: object) -> RenderedAsset:
            observed.append(os.environ.get("MOCK_MODE"))
            observed_ledger.append(getattr(self, "rights_ledger", None))
            return RenderedAsset(
                provider=RenderProvider.REMOTION,
                render_id="render-bridge-test",
                output_path=str(tmp_path / "render.mp4"),
                content_sha256="a" * 64,
            )

    settings = Settings(
        mock_mode=True,
        render_output_dir=tmp_path,
        audit_enabled=False,
        _env_file=None,
    )
    monkeypatch.setenv("MOCK_MODE", "false")
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)
    monkeypatch.setattr(
        pipeline_graph,
        "VideoRenderService",
        FakeVideoRenderService,
    )

    brief = _brief()
    state = PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        target_accounts=["example_creator_b"],
        scouted_videos=[brief.source],
        active_brief=brief,
    )

    await pipeline_graph.render_node(state)

    assert observed == ["true"]
    assert len(observed_ledger) == 1
    assert observed_ledger[0].__class__.__name__ == "RightsLedger"
