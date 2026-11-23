"""Deterministic edits applied to a rejected brief.

A rejection now carries a reason, and most reasons name a change precise enough
to make without a model: shorter, different metadata, remove the mark. Editing
the existing brief rather than regenerating it is what makes those repairs
accurate - one note changes one thing, and the change can be asserted instead of
trusted. Regeneration re-rolls every decision at once, so a complaint about
pacing can quietly cost the hook that was fine.

Pure by construction: no settings, no I/O, no model calls. The whole surface is
testable without the graph, which is the point of keeping it out of the nodes.
"""

from __future__ import annotations

from dataclasses import dataclass

from models import (
    MAX_TARGET_RENDER_SECONDS,
    PREFERRED_TARGET_RENDER_SECONDS,
    CreativeBrief,
    VideoEditClip,
)
from services.reviewer_feedback import FeedbackCategory

# Trim a fifth at a time: enough that the reviewer can see the difference, small
# enough that one impatient tap does not gut the edit.
_TRIM_FRACTION = 0.2

# Below this a clip reads as a glitch rather than a shot.
_MIN_CLIP_SECONDS = 2.0

_ALREADY_MINIMAL = "already at the minimum length"

# Reasons that condemn the footage rather than the edit. Re-cutting a clip the
# reviewer called boring cannot make it interesting, so the source is dropped
# and the next already-analysed candidate is tried instead.
_WRONG_CLIP_REASONS = frozenset(
    {FeedbackCategory.BORING_SOURCE, FeedbackCategory.NO_TENNIS_ACTION}
)

# Reasons that need judgement rather than arithmetic. The strategist rebuilds
# the brief, so no partially-edited one is handed to it.
_STRATEGIST_REASONS = _WRONG_CLIP_REASONS | {
    FeedbackCategory.WEAK_MOMENT,
    FeedbackCategory.WEAK_HOOK,
}


@dataclass(frozen=True)
class RevisionPlan:
    """What to redo for one rejection, and what to tell the reviewer.

    ``route`` names the graph node the repair re-enters: ``optimize``
    regenerates metadata against the existing render, ``render`` rebuilds the
    video, ``strategy`` re-cuts it, and ``end`` means the reason cannot be acted
    on and the run should stop. ``brief`` is set only when the plan edited it.
    ``discards_source`` marks the rejections aimed at the footage rather than
    what was made of it.
    """

    route: str
    brief: CreativeBrief | None
    summary: str
    discards_source: bool = False


def plan_revision(
    brief: CreativeBrief,
    reason: FeedbackCategory,
    *,
    feedback: str | None,
) -> RevisionPlan:
    """Map a reviewer's reason onto the narrowest repair that can serve it.

    ``feedback`` is the reviewer's free text. It is carried to whichever stage
    runs but never decides the route: the reviewer pressed a button saying why,
    and that answer outranks anything inferred from their prose.
    """

    if reason is FeedbackCategory.BAD_METADATA:
        return RevisionPlan(
            route="optimize",
            brief=None,
            summary="regenerating the title, caption and hashtags",
        )
    if reason is FeedbackCategory.SOURCE_WATERMARK:
        # The brief was right. What changed is that the renderer now has the
        # intervals this rejection recorded, so the same plan renders clean.
        return RevisionPlan(
            route="render",
            brief=None,
            summary="re-rendering with the creator's mark removed",
        )
    if reason is FeedbackCategory.TOO_LONG:
        return _plan_trim(brief)
    if reason in _STRATEGIST_REASONS:
        discards_source = reason in _WRONG_CLIP_REASONS
        return RevisionPlan(
            route="strategy",
            # Left alone deliberately: the strategist rebuilds it, and handing
            # over a half-edited brief would mix a mechanical change into a
            # generated one, so neither could be judged on its own.
            brief=None,
            summary=(
                "trying the next clip"
                if discards_source
                else (
                    "rewriting the hook"
                    if reason is FeedbackCategory.WEAK_HOOK
                    else "re-cutting the same clip"
                )
            ),
            discards_source=discards_source,
        )
    return RevisionPlan(
        route="end",
        brief=None,
        summary="that reason names nothing the pipeline can repair",
    )


def _plan_trim(brief: CreativeBrief) -> RevisionPlan:
    """Shorten the edit from the tail, never breaching the duration rule.

    Clip starts are left alone. Moving one would re-cut the moment the reviewer
    chose, which is a different complaint than the one they made.
    """

    total = sum(clip.duration_seconds for clip in brief.clips)
    target = max(PREFERRED_TARGET_RENDER_SECONDS, total * (1.0 - _TRIM_FRACTION))
    excess = total - target
    if excess <= 0:
        return RevisionPlan(route="end", brief=None, summary=_ALREADY_MINIMAL)

    trimmed: list[VideoEditClip] = list(brief.clips)
    for index in range(len(trimmed) - 1, -1, -1):
        if excess <= 0:
            break
        clip = trimmed[index]
        take = min(clip.duration_seconds - _MIN_CLIP_SECONDS, excess)
        if take <= 0:
            continue
        trimmed[index] = clip.model_copy(update={"end_time": clip.end_time - take})
        excess -= take

    new_total = sum(clip.duration_seconds for clip in trimmed)
    if new_total >= total or not (
        PREFERRED_TARGET_RENDER_SECONDS <= new_total <= MAX_TARGET_RENDER_SECONDS
    ):
        return RevisionPlan(route="end", brief=None, summary=_ALREADY_MINIMAL)

    return RevisionPlan(
        route="render",
        brief=brief.model_copy(update={"clips": trimmed}),
        summary=f"{total:.0f}s to {new_total:.0f}s",
    )
