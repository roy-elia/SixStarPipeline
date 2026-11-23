"""Publishing unreviewed, and the two cases that must never qualify.

A mark the edit moved away from leaves nothing to review: every frame that
ships was photographed without it. A mark that was *repaired* is the opposite -
pixels were synthesised, and that is where every measured failure has been. The
third case is the dangerous one: a render with no mark at all is the ordinary
render, and a rule phrased as "nothing was reconstructed" would auto-approve the
entire pipeline rather than just watermark handling.
"""

from __future__ import annotations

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


def _state(resolution: str | None, *, error: str | None = None) -> PipelineState:
    source = SourceVideoAsset(
        platform=Platform.TIKTOK,
        origin_account="example_creator_c",
        video_url="https://www.tiktok.com/@example_creator_c/video/7000000000000000015",
        source_id="7000000000000000015",
        view_count=100, comment_count=10, save_count=5, audio_id="a",
        raw_transcript="A complete tennis rally ends with a passing shot winner.",
    )
    brief = CreativeBrief(
        source=source,
        hook_text="A complete rally ends in a passing shot winner",
        clips=[VideoEditClip(start_time=0, end_time=30, overlay_text=None)],
        fact_checks=[],
    )
    return PipelineState(
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        target_accounts=["example_creator_c"],
        scouted_videos=[source],
        active_brief=brief,
        render_output=RenderedAsset(
            provider=RenderProvider.REMOTION,
            render_id="remotion-test",
            output_path="/tmp/render.mp4",
            content_sha256="a" * 64,
            source_mark_resolution=resolution,
            error_message=error,
        ),
    )


def _enable(monkeypatch, **updates):
    settings = Settings(mock_mode=True, audit_enabled=False,
                        auto_approve_avoided_source_marks=True,
                        _env_file=None, **updates)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)
    return settings


@pytest.mark.parametrize("resolution", ["shifted", "trimmed", "cropped"])
def test_a_mark_the_edit_moved_away_from_needs_no_review(
    monkeypatch: pytest.MonkeyPatch, resolution: str
) -> None:
    _enable(monkeypatch)
    grant = pipeline_graph._auto_approval_grant(_state(resolution))
    assert grant is not None and resolution in grant


def test_a_repaired_mark_still_goes_to_a_human(monkeypatch: pytest.MonkeyPatch) -> None:
    """Synthesised pixels are exactly what a reviewer is for."""

    _enable(monkeypatch)
    assert pipeline_graph._auto_approval_grant(_state("repaired")) is None


def test_a_render_with_no_mark_is_not_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rule is about watermark handling, not about review in general.

    Most renders carry no mark. Keying on "nothing was reconstructed" instead of
    "a mark was found and avoided" would hand the whole pipeline an approval it
    was never asked for.
    """

    _enable(monkeypatch)
    assert pipeline_graph._auto_approval_grant(_state(None)) is None


def test_nothing_is_auto_approved_while_the_setting_is_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(mock_mode=True, audit_enabled=False, _env_file=None)
    assert settings.auto_approve_avoided_source_marks is False
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)
    for resolution in ("shifted", "trimmed", "cropped", "repaired", None):
        assert pipeline_graph._auto_approval_grant(_state(resolution)) is None


def test_strict_quality_never_bypasses_human_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable(monkeypatch, source_watermark_quality_profile="strict")
    assert pipeline_graph._auto_approval_grant(_state("trimmed")) is None


def test_a_failed_render_is_never_auto_approved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable(monkeypatch)
    assert pipeline_graph._auto_approval_grant(
        _state("trimmed", error="TimeoutError: render exceeded 1200s")
    ) is None


def test_the_node_skips_the_interrupt_and_records_why(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The interrupt is what blocks on a human; qualifying must not reach it."""

    _enable(monkeypatch)
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        pipeline_graph, "_audit_transition",
        lambda name, state, update, payload=None: events.append((name, payload or {})),
    )

    def _never(*_args: object, **_kwargs: object):
        raise AssertionError("interrupt() was reached for an auto-approved render")

    monkeypatch.setattr(pipeline_graph, "interrupt", _never)

    update = pipeline_graph.human_approval_node(_state("trimmed"))

    assert update["approval_status"] == "approved"
    assert [name for name, _ in events] == ["approval_auto_granted"]
    assert events[0][1]["source_mark_resolution"] == "trimmed"


def test_a_repaired_render_still_reaches_the_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable(monkeypatch)
    monkeypatch.setattr(pipeline_graph, "_audit_transition",
                        lambda *a, **k: None)
    reached: list[bool] = []

    def _interrupt(_payload):
        reached.append(True)
        raise RuntimeError("stop here")

    monkeypatch.setattr(pipeline_graph, "interrupt", _interrupt)
    with pytest.raises(RuntimeError, match="stop here"):
        pipeline_graph.human_approval_node(_state("repaired"))
    assert reached == [True]
