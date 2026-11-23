"""Deterministic brief edits applied to a rejected render.

The point of this module is that most rejections name a change precise enough to
make without a model. These tests hold that line: a repair either changes the
thing the reason named, provably, or it declines and the run ends.
"""

from __future__ import annotations

import pytest

from models import (
    MAX_TARGET_RENDER_SECONDS,
    MIN_TARGET_RENDER_SECONDS,
    CreativeBrief,
    Platform,
    SourceVideoAsset,
    VideoEditClip,
)
from services.brief_revision import RevisionPlan, plan_revision
from services.reviewer_feedback import FeedbackCategory


def _source() -> SourceVideoAsset:
    return SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account="example_creator_i",
        video_url="https://cdn.example.com/source.mp4",
        view_count=1,
        comment_count=1,
        save_count=1,
        audio_id="sound-1",
        raw_transcript="Alcaraz rips a return winner.",
    )


def _brief(*spans: tuple[float, float]) -> CreativeBrief:
    return CreativeBrief(
        source=_source(),
        hook_text="Alcaraz return winner",
        clips=[VideoEditClip(start_time=a, end_time=b) for a, b in spans],
        fact_checks=[],
    )


def _total(brief: CreativeBrief) -> float:
    return sum(clip.duration_seconds for clip in brief.clips)


def test_too_long_trims_the_edit_and_stays_inside_the_duration_rule() -> None:
    brief = _brief((0, 20), (30, 55))  # 45s, the maximum

    plan = plan_revision(brief, FeedbackCategory.TOO_LONG, feedback=None)

    assert plan.route == "render"
    assert plan.brief is not None
    assert MIN_TARGET_RENDER_SECONDS <= _total(plan.brief) < 45.0
    assert _total(plan.brief) <= MAX_TARGET_RENDER_SECONDS


def test_too_long_trims_from_the_end_first() -> None:
    """The payoff is at the end, but so is the drag; the tail is what runs long."""

    brief = _brief((0, 20), (30, 55))

    plan = plan_revision(brief, FeedbackCategory.TOO_LONG, feedback=None)

    assert plan.brief.clips[0].end_time == 20.0
    assert plan.brief.clips[1].end_time < 55.0


def test_too_long_refuses_when_the_edit_is_already_at_the_floor() -> None:
    """Declining costs nothing; a render that cannot shorten costs everything."""

    brief = _brief((0, 30))  # exactly the minimum

    plan = plan_revision(brief, FeedbackCategory.TOO_LONG, feedback=None)

    assert plan == RevisionPlan(
        route="end", brief=None, summary="already at the minimum length"
    )


def test_no_clip_is_trimmed_below_the_floor() -> None:
    """A clip cut to a flicker reads as a glitch, not an edit."""

    brief = _brief((0, 40), (100, 102.5))  # 42.5s, second clip only 2.5s

    plan = plan_revision(brief, FeedbackCategory.TOO_LONG, feedback=None)

    assert plan.brief is not None
    assert all(clip.duration_seconds >= 2.0 for clip in plan.brief.clips)


def test_the_trim_leaves_clip_starts_alone() -> None:
    """Moving a start would re-cut the moment; only the tail is negotiable."""

    brief = _brief((0, 20), (30, 55))

    plan = plan_revision(brief, FeedbackCategory.TOO_LONG, feedback=None)

    assert [clip.start_time for clip in plan.brief.clips] == [0.0, 30.0]


@pytest.mark.parametrize(
    ("reason", "route"),
    [
        (FeedbackCategory.BAD_METADATA, "optimize"),
        (FeedbackCategory.SOURCE_WATERMARK, "render"),
        (FeedbackCategory.TOO_LONG, "render"),
    ],
)
def test_each_actionable_reason_routes_to_its_narrowest_repair(reason, route) -> None:
    plan = plan_revision(_brief((0, 20), (30, 55)), reason, feedback=None)

    assert plan.route == route


def test_the_metadata_route_never_touches_the_brief() -> None:
    """Bad metadata is the cheap case: no brief edit, and no render either."""

    plan = plan_revision(
        _brief((0, 30)), FeedbackCategory.BAD_METADATA, feedback="title is clickbait"
    )

    assert plan.route == "optimize"
    assert plan.brief is None


def test_the_watermark_route_re_renders_without_editing_the_brief() -> None:
    """The plan was right; what changed is what the renderer now knows to remove."""

    plan = plan_revision(
        _brief((0, 30)), FeedbackCategory.SOURCE_WATERMARK, feedback="mark at 16-21s"
    )

    assert plan.route == "render"
    assert plan.brief is None


@pytest.mark.parametrize(
    "reason",
    [
        FeedbackCategory.WEAK_MOMENT,
        FeedbackCategory.BORING_SOURCE,
        FeedbackCategory.NO_TENNIS_ACTION,
        FeedbackCategory.WEAK_HOOK,
    ],
)
def test_the_subjective_reasons_reach_the_strategist(reason) -> None:
    """These need judgement, not arithmetic, so they go back to the model.

    The brief is left alone: the strategist rebuilds it, and handing it a
    half-edited one would mix a mechanical change into a generated one.
    """

    plan = plan_revision(_brief((0, 30)), reason, feedback=None)

    assert plan.route == "strategy"
    assert plan.brief is None


def test_other_still_ends_the_run() -> None:
    """An unclassified note cannot be routed honestly, so it is not routed."""

    plan = plan_revision(_brief((0, 30)), FeedbackCategory.OTHER, feedback=None)

    assert plan.route == "end"
    assert plan.brief is None


def test_a_wrong_clip_is_named_as_one_so_the_source_can_be_dropped() -> None:
    """Re-cutting footage the reviewer called boring cannot fix it."""

    for reason in (FeedbackCategory.BORING_SOURCE, FeedbackCategory.NO_TENNIS_ACTION):
        plan = plan_revision(_brief((0, 30)), reason, feedback=None)

        assert plan.discards_source is True

    for reason in (FeedbackCategory.WEAK_MOMENT, FeedbackCategory.WEAK_HOOK):
        plan = plan_revision(_brief((0, 30)), reason, feedback=None)

        assert plan.discards_source is False
