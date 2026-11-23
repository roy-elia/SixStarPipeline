"""A render that produced no file must be visible, and must be retried once.

Thirty percent of render attempts have failed - sixteen of twenty to timeout -
and every one of them discarded a candidate that had already passed preflight,
discovery, the quality gates, rights, vision and the strategist. None of it was
visible: the audit event was named `render_completed` and fired on failure too,
carrying `output_path: None`, and the graph then exited cleanly. The name said
success, the exit looked clean, and the most expensive artifact in the pipeline
was gone with no retry.
"""

from __future__ import annotations

import pytest

import graph as pipeline_graph
from config import Settings
from models import (
    CreativeBrief,
    PipelineStage,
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


def _timed_out() -> RenderedAsset:
    return RenderedAsset(
        provider=RenderProvider.REMOTION,
        render_id="render-timeout",
        output_path=None,
        error_message="TimeoutError: remotion render exceeded 1200s",
    )


def _source_unavailable() -> RenderedAsset:
    return RenderedAsset(
        provider=RenderProvider.REMOTION,
        render_id="render-source-unavailable",
        output_path=None,
        error_message="ValueError: source URL hostname could not be resolved",
        failure_kind="source_access",
    )


def _dependency_missing() -> RenderedAsset:
    return RenderedAsset(
        provider=RenderProvider.REMOTION,
        render_id="render-dependency-missing",
        error_message="Module not found: Can't resolve '@remotion/media'",
        failure_kind="render",
    )


def _rendered(tmp_path) -> RenderedAsset:
    return RenderedAsset(
        provider=RenderProvider.REMOTION,
        render_id="render-ok",
        output_path=str(tmp_path / "render.mp4"),
        content_sha256="a" * 64,
    )


def _state(brief: CreativeBrief) -> PipelineState:
    return PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        target_accounts=["example_creator_b"],
        scouted_videos=[brief.source],
        active_brief=brief,
    )


def _install(monkeypatch, tmp_path, results: list[RenderedAsset]) -> list[int]:
    """Wire a renderer that returns `results` in order; report attempt count."""

    attempts: list[int] = []

    class FakeVideoRenderService:
        def __init__(self, *, settings: Settings) -> None:
            self.settings = settings

        async def __aenter__(self) -> "FakeVideoRenderService":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def render_video(self, brief: CreativeBrief, **_kwargs: object):
            attempts.append(1)
            return results[min(len(attempts) - 1, len(results) - 1)]

    settings = Settings(
        mock_mode=True,
        render_output_dir=tmp_path,
        audit_enabled=False,
        _env_file=None,
    )
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)
    monkeypatch.setattr(pipeline_graph, "VideoRenderService", FakeVideoRenderService)
    return attempts


def _capture_events(monkeypatch) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []

    def _record(event_type, state, update, payload=None):
        events.append((event_type, payload or {}))

    monkeypatch.setattr(pipeline_graph, "_audit_transition", _record)
    return events


@pytest.mark.asyncio
async def test_a_render_that_produced_no_file_is_not_recorded_as_completed(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """`render_completed` on a failure is why a 30% loss stayed invisible."""

    _install(monkeypatch, tmp_path, [_timed_out()])
    events = _capture_events(monkeypatch)

    update = await pipeline_graph.render_node(_state(_brief()))

    assert [name for name, _ in events] == ["render_failed"]
    assert update["current_stage"] == PipelineStage.FAILED.value


@pytest.mark.asyncio
async def test_a_failed_render_is_retried_before_the_candidate_is_discarded(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """The timeouts are machine contention, so the second attempt often lands.

    Discarding on the first failure throws away everything the run already
    spent - discovery, gates, rights, vision and the strategist - to save one
    retry of the only step that failed.
    """

    attempts = _install(monkeypatch, tmp_path, [_timed_out(), _rendered(tmp_path)])
    events = _capture_events(monkeypatch)

    update = await pipeline_graph.render_node(_state(_brief()))

    assert len(attempts) == 2
    assert update["current_stage"] == PipelineStage.RENDERING.value
    assert [name for name, _ in events] == ["render_completed"]


@pytest.mark.asyncio
async def test_render_phase_timings_accumulate_across_retries(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    first = _timed_out().model_copy(
        update={"phase_timings": {"watermark": 2.0, "render": 10.0}}
    )
    second = _rendered(tmp_path).model_copy(
        update={"phase_timings": {"watermark": 3.0, "render": 20.0}}
    )
    _install(monkeypatch, tmp_path, [first, second])
    events = _capture_events(monkeypatch)

    update = await pipeline_graph.render_node(_state(_brief()))

    assert update["render_output"]["phase_timings"] == {
        "watermark": 5.0,
        "render": 30.0,
    }
    assert events[0][1]["phase_timings"] == {
        "watermark": 5.0,
        "render": 30.0,
    }


@pytest.mark.asyncio
async def test_a_render_that_worked_is_never_retried(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Renders are the scarcest resource on this machine; never spend two."""

    attempts = _install(monkeypatch, tmp_path, [_rendered(tmp_path)])

    await pipeline_graph.render_node(_state(_brief()))

    assert len(attempts) == 1


@pytest.mark.asyncio
async def test_exhausting_the_attempts_reports_every_one_of_them(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """A run that burned two renders and published nothing has to say so."""

    attempts = _install(monkeypatch, tmp_path, [_timed_out(), _timed_out()])
    events = _capture_events(monkeypatch)

    update = await pipeline_graph.render_node(_state(_brief()))

    assert len(attempts) == 2
    assert [name for name, _ in events] == ["render_failed"]
    assert events[0][1]["attempts"] == 2
    assert len(events[0][1]["repair_policy_fingerprint"]) == 64
    assert update["current_stage"] == PipelineStage.FAILED.value


def _unrepairable() -> RenderedAsset:
    return RenderedAsset(
        provider=RenderProvider.REMOTION,
        render_id="render-watermark",
        output_path=None,
        error_message=(
            "SourceMarkUnrepairable: clean-plate could not repair the 1 detected "
            "source watermark region(s), and it could not be framed out either: "
            "clean-plate verification refused it - subject: 20 frame(s) changed "
            "pixels on the moving subject; worst 1665 px at frame 1206"
        ),
        source_mark_unrepairable=True,
    )


@pytest.mark.asyncio
async def test_an_unremovable_watermark_is_not_retried(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """The retry exists for contention, and this is not that.

    The mark either comes out of this footage or it does not; a second attempt
    re-downloads, re-scans and re-repairs to reach the identical answer. With a
    clean-plate pass in the chain that is another ~12 minutes of every core,
    inside a cycle the scheduler kills at 30.
    """

    attempts = _install(
        monkeypatch, tmp_path, [_unrepairable(), _rendered(tmp_path)]
    )
    monkeypatch.setattr(
        pipeline_graph.SourceRejectionCache, "record", lambda *a, **k: None
    )
    events = _capture_events(monkeypatch)

    update = await pipeline_graph.render_node(_state(_brief()))

    assert len(attempts) == 1, "a deterministic failure must not buy a second attempt"
    assert update["current_stage"] == PipelineStage.FAILED.value
    assert events[0][1]["source_mark_unrepairable"] is True


@pytest.mark.asyncio
async def test_a_timeout_is_still_retried_after_the_watermark_carve_out(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """The carve-out must not quietly disable the retry it was carved out of."""

    attempts = _install(monkeypatch, tmp_path, [_timed_out(), _rendered(tmp_path)])

    update = await pipeline_graph.render_node(_state(_brief()))

    assert len(attempts) == 2
    assert update["current_stage"] == PipelineStage.RENDERING.value


@pytest.mark.asyncio
async def test_a_missing_renderer_dependency_is_not_retried(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    attempts = _install(monkeypatch, tmp_path, [_dependency_missing(), _rendered(tmp_path)])
    events = _capture_events(monkeypatch)

    update = await pipeline_graph.render_node(_state(_brief()))

    assert len(attempts) == 1
    assert update["current_stage"] == PipelineStage.FAILED.value
    assert update["render_output"]["failure_code"] == "renderer_dependency_missing"
    assert events[0][1]["failure_code"] == "renderer_dependency_missing"


@pytest.mark.asyncio
async def test_source_access_failure_selects_next_qualified_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    brief = _brief()
    alternate = brief.source.model_copy(
        update={
            "source_id": "alternate123",
            "video_url": "https://www.youtube.com/shorts/alternate123",
        }
    )
    state = _state(brief).model_copy(
        update={"scouted_videos": [brief.source, alternate]}
    )
    attempts = _install(monkeypatch, tmp_path, [_source_unavailable()])
    events = _capture_events(monkeypatch)

    update = await pipeline_graph.render_node(state)

    assert len(attempts) == 1
    assert update["current_stage"] == PipelineStage.STRATEGY.value
    assert update["render_source_failovers"] == 1
    assert update["excluded_source_keys"] == ["youtube_shorts:example123"]
    assert events[0][1]["source_failover"] is True
    assert pipeline_graph._route_after_render(
        state.model_copy(update=update)
    ) == "strategy"


@pytest.mark.asyncio
async def test_source_access_failure_without_alternative_fails_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    attempts = _install(monkeypatch, tmp_path, [_source_unavailable()])

    update = await pipeline_graph.render_node(_state(_brief()))

    assert len(attempts) == 1
    assert update["current_stage"] == PipelineStage.FAILED.value


@pytest.mark.asyncio
async def test_an_unremovable_watermark_retires_the_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Otherwise the scout re-picks the same clip on the next cycle, forever.

    Nothing else records a render failure anywhere durable: the run's own
    `excluded_source_keys` is per-run state the scout never reads, and the
    budget ledger only counts successes. The rejection cache is keyed on
    platform:source_id before the download, so it is the one place that stops
    the clip being paid for again.
    """

    recorded: list[tuple[str, str]] = []

    def _record(self, source, *, reason: str) -> None:
        recorded.append((source.source_id or "", reason))

    _install(monkeypatch, tmp_path, [_unrepairable()])
    monkeypatch.setattr(pipeline_graph.SourceRejectionCache, "record", _record)

    await pipeline_graph.render_node(_state(_brief()))

    assert len(recorded) == 1
    source_id, reason = recorded[0]
    assert source_id == "example123"
    assert "watermark" in reason


@pytest.mark.asyncio
async def test_an_unremovable_watermark_selects_an_alternate_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """One bad source must not discard another qualified source in the run."""

    brief = _brief()
    alternate = brief.source.model_copy(
        update={
            "source_id": "alternate123",
            "video_url": "https://www.youtube.com/shorts/alternate123",
        }
    )
    state = _state(brief).model_copy(
        update={"scouted_videos": [brief.source, alternate]}
    )
    attempts = _install(monkeypatch, tmp_path, [_unrepairable()])
    monkeypatch.setattr(
        pipeline_graph.SourceRejectionCache, "record", lambda *a, **k: None
    )
    events = _capture_events(monkeypatch)

    update = await pipeline_graph.render_node(state)

    assert len(attempts) == 1, "the same source must not be rendered twice"
    assert update["current_stage"] == PipelineStage.STRATEGY.value
    assert update["render_source_failovers"] == 1
    assert update["excluded_source_keys"] == ["youtube_shorts:example123"]
    assert events[0][1]["source_failover"] is True
    assert pipeline_graph._route_after_render(
        state.model_copy(update=update)
    ) == "strategy"


@pytest.mark.asyncio
async def test_an_ordinary_render_failure_does_not_retire_the_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """A timeout says the machine was busy, not that the footage is unusable."""

    recorded: list[str] = []
    _install(monkeypatch, tmp_path, [_timed_out(), _timed_out()])
    monkeypatch.setattr(
        pipeline_graph.SourceRejectionCache,
        "record",
        lambda self, source, *, reason: recorded.append(reason),
    )

    await pipeline_graph.render_node(_state(_brief()))

    assert recorded == []
