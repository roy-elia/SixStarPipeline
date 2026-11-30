---
owner: roy-elia
status: needs-review
review_note: Copied from AlcarazAttackPipeline on 2026-11-23 and still describes the Alcaraz tennis project; do not rely on it for Six Star until the owner reviews it.
last_updated: 2026-11-24
source_of_truth: local
tags: []
---
# Reject-with-reason revision loop, phase 1 — Implementation Plan

> Note: examples in this document come from the tennis version (AlcarazAttackPipeline) that Six Star was adapted from.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make rejecting a video on Telegram carry a reason that the pipeline acts on, returning a corrected video for review, for the three deterministic reasons: bad metadata, too long, and visible watermark.

**Architecture:** Rejection collects a reason from an inline keyboard instead of ending the run. A pure module turns `(brief, reason)` into a `RevisionPlan` naming a route and an optionally edited brief. A `revision` node applies it and routes back into the existing graph; the approval worker loops around the `_pending_interrupt_payload` primitive it already has. Nothing is re-sent unless a fingerprint proves it changed.

**Tech Stack:** Python 3.11, pydantic v2 (`StrictSchema`), LangGraph with a SQLite checkpointer, pytest, ruff (`E4`, `E7`, `E9`, `F`).

**Spec:** `docs/specs/2026-08-13-reject-reason-revision-loop-design.md`

**Out of scope (phase 2):** weak hook, weak moment, and the wrong-clip fallback to the next scouted candidate. Those need strategist changes and carry the model-dependent accuracy risk. Nothing here depends on them.

---

## File Structure

- **Create** `services/brief_revision.py` — pure functions mapping a reason to a route and an edited brief. No I/O, no model calls, no settings. The only new unit with real logic, and the only one testable without the graph.
- **Create** `tests/test_brief_revision.py` — unit tests for the above.
- **Create** `tests/test_revision_loop.py` — graph and worker level tests for routing, the no-op guard, and the round cap.
- **Modify** `models.py` — `PipelineStage.REVISING`, four `PipelineState` fields, `revision_fingerprint` helper.
- **Modify** `services/reviewer_feedback.py` — `TelegramReviewOutcome.reason`.
- **Modify** `services/telegram.py` — reason keyboard and the callback branch that collects it.
- **Modify** `graph.py` — `revision_node`, `_route_after_approval` fan-out, `_route_after_revision`, edges.
- **Modify** `approval_worker.py` — resume payload carries the reason; the review becomes a bounded loop; render budget per revision round.
- **Modify** `supervisor.py` — approval timeout derived from the round cap.
- **Modify** `config.py` — `revision_max_rounds`.

---

### Task 1: Configuration and state

**Files:**
- Modify: `config.py` (near `run_budget_max_daily_renders`, around line 200)
- Modify: `models.py:65-77` (`PipelineStage`), `models.py:1007+` (`PipelineState`)
- Test: `tests/test_revision_loop.py`

- [ ] **Step 1: Write the failing test**

Create `tests/test_revision_loop.py`:

```python
"""Reject-with-reason revision loop."""

from __future__ import annotations

from config import Settings
from models import PipelineStage, PipelineState, Platform


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


def test_revision_rounds_default_to_two_and_zero_disables() -> None:
    assert _settings().revision_max_rounds == 2
    assert _settings(revision_max_rounds=0).revision_max_rounds == 0


def test_pipeline_state_carries_revision_progress() -> None:
    state = PipelineState(
        destination_platform=Platform.TIKTOK,
        target_accounts=[],
    )

    assert state.revision_round == 0
    assert state.revision_reason is None
    assert state.revision_feedback is None
    assert state.excluded_source_keys == []
    assert state.revision_fingerprint is None
    assert PipelineStage.REVISING.value == "revising"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python -m pytest tests/test_revision_loop.py -v`
Expected: FAIL with `AttributeError` / `ValidationError` on `revision_max_rounds`.

- [ ] **Step 3: Add the setting**

In `config.py`, immediately after the `run_budget_max_daily_publish_attempts` field:

```python
    revision_max_rounds: int = Field(
        default=2, ge=0, le=5,
        description=(
            "Revision rounds a single review may request before a rejection "
            "becomes terminal. Zero disables the revision loop entirely and "
            "restores plain terminal rejection."
        ),
    )
```

- [ ] **Step 4: Add the stage and state fields**

In `models.py`, add to `PipelineStage` after `REJECTED`:

```python
    REVISING = "revising"
```

Add to `PipelineState`, after `scouted_videos`:

```python
    revision_round: int = Field(
        default=0, ge=0,
        description="Revision rounds already spent on the current render.",
    )
    revision_reason: FeedbackCategory | None = Field(
        default=None,
        description="Reviewer-selected reason driving the current revision.",
    )
    revision_feedback: str | None = Field(
        default=None,
        max_length=MAX_FEEDBACK_TEXT_LENGTH,
        description="Reviewer free text accompanying the selected reason.",
    )
    excluded_source_keys: list[str] = Field(
        default_factory=list,
        max_length=50,
        description="Source keys the reviewer rejected outright this run.",
    )
    revision_fingerprint: str | None = Field(
        default=None,
        description=(
            "Digest of the brief, metadata and render last shown to the "
            "reviewer, used to refuse re-sending an unchanged revision."
        ),
    )
```

Import `FeedbackCategory` and `MAX_FEEDBACK_TEXT_LENGTH` from `services.reviewer_feedback` at the top of `models.py` only if no import cycle results; if `services.reviewer_feedback` imports `models`, declare `revision_reason: str | None` instead and validate against `FeedbackCategory` values in the revision node. Check with:

Run: `python -c "import services.reviewer_feedback, models"`

- [ ] **Step 5: Run test to verify it passes**

Run: `python -m pytest tests/test_revision_loop.py -v`
Expected: PASS, 2 passed.

- [ ] **Step 6: Commit**

```bash
git add config.py models.py tests/test_revision_loop.py
git commit -m "Give the pipeline somewhere to record a revision in progress"
```

---

### Task 2: The fingerprint that refuses a no-op

**Files:**
- Modify: `models.py` (module-level function, after `PipelineState`)
- Test: `tests/test_revision_loop.py`

- [ ] **Step 1: Write the failing test**

Append to `tests/test_revision_loop.py`:

```python
from models import revision_fingerprint


def test_fingerprint_changes_only_when_reviewed_content_changes() -> None:
    brief = {"hook_text": "Alcaraz return winner", "clips": [{"start_time": 0, "end_time": 30}]}
    metadata = {"title": "Alcaraz return winner"}

    baseline = revision_fingerprint(brief=brief, metadata=metadata, content_sha256="a" * 64)

    assert baseline == revision_fingerprint(
        brief=brief, metadata=metadata, content_sha256="a" * 64
    )
    assert baseline != revision_fingerprint(
        brief=brief, metadata={"title": "Different"}, content_sha256="a" * 64
    )
    assert baseline != revision_fingerprint(
        brief=brief, metadata=metadata, content_sha256="b" * 64
    )


def test_fingerprint_ignores_key_order() -> None:
    first = revision_fingerprint(
        brief={"a": 1, "b": 2}, metadata=None, content_sha256=""
    )
    second = revision_fingerprint(
        brief={"b": 2, "a": 1}, metadata=None, content_sha256=""
    )

    assert first == second
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python -m pytest tests/test_revision_loop.py -k fingerprint -v`
Expected: FAIL with `ImportError: cannot import name 'revision_fingerprint'`.

- [ ] **Step 3: Implement**

Add to `models.py` (`hashlib` and `json` are already imported; add them if not):

```python
def revision_fingerprint(
    *,
    brief: dict | None,
    metadata: dict | None,
    content_sha256: str,
) -> str:
    """Digest what the reviewer was shown, so an unchanged revision is detectable.

    A revision that produces the same brief, the same metadata and the same
    render is not a revision. Sending it back would cost the reviewer a round
    and their attention for nothing, so the loop refuses it rather than
    trusting each route to police itself.
    """

    payload = json.dumps(
        {"brief": brief, "metadata": metadata, "content_sha256": content_sha256},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
```

- [ ] **Step 4: Run test to verify it passes**

Run: `python -m pytest tests/test_revision_loop.py -v`
Expected: PASS, 4 passed.

- [ ] **Step 5: Commit**

```bash
git add models.py tests/test_revision_loop.py
git commit -m "Make an unchanged revision detectable before it is sent"
```

---

### Task 3: services/brief_revision.py — the trim

**Files:**
- Create: `services/brief_revision.py`
- Test: `tests/test_brief_revision.py`

- [ ] **Step 1: Write the failing test**

Create `tests/test_brief_revision.py`:

```python
"""Deterministic brief edits applied to a rejected render."""

from __future__ import annotations

from models import CreativeBrief, Platform, SourceVideoAsset, VideoEditClip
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


def test_too_long_trims_the_edit_and_stays_inside_the_duration_rule() -> None:
    brief = _brief((0, 20), (30, 55))  # 45s, the maximum

    plan = plan_revision(brief, FeedbackCategory.TOO_LONG, feedback=None)

    assert plan.route == "render"
    assert plan.brief is not None
    total = sum(clip.duration_seconds for clip in plan.brief.clips)
    assert 30.0 <= total < 45.0


def test_too_long_trims_from_the_end_first() -> None:
    brief = _brief((0, 20), (30, 55))

    plan = plan_revision(brief, FeedbackCategory.TOO_LONG, feedback=None)

    assert plan.brief.clips[0].end_time == 20.0
    assert plan.brief.clips[1].end_time < 55.0


def test_too_long_refuses_when_the_edit_is_already_at_the_floor() -> None:
    brief = _brief((0, 30))  # exactly 30s, cannot be shortened

    plan = plan_revision(brief, FeedbackCategory.TOO_LONG, feedback=None)

    assert plan == RevisionPlan(route="end", brief=None, summary="already at the minimum length")


def test_no_clip_is_trimmed_below_the_floor() -> None:
    brief = _brief((0, 40), (100, 102.5))  # 42.5s, second clip only 2.5s

    plan = plan_revision(brief, FeedbackCategory.TOO_LONG, feedback=None)

    assert all(clip.duration_seconds >= 2.0 for clip in plan.brief.clips)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python -m pytest tests/test_brief_revision.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'services.brief_revision'`.

- [ ] **Step 3: Implement**

Create `services/brief_revision.py`:

```python
"""Deterministic edits applied to a rejected brief.

A rejection carries a reason, and most reasons name a change precise enough to
make without a model: shorter, different metadata, remove the mark. Editing the
existing brief rather than regenerating it means one note changes one thing, and
the change can be asserted rather than trusted.

Pure by construction - no settings, no I/O, no model calls - so the whole
surface is testable without the graph.
"""

from __future__ import annotations

from dataclasses import dataclass

from models import (
    MAX_TARGET_RENDER_SECONDS,
    MIN_TARGET_RENDER_SECONDS,
    CreativeBrief,
    VideoEditClip,
)
from services.reviewer_feedback import FeedbackCategory

# Trim a fifth at a time. Enough that the reviewer can see the difference,
# small enough that one impatient tap does not gut the edit.
_TRIM_FRACTION = 0.2

# No clip survives as a frame or two; below this it reads as a glitch.
_MIN_CLIP_SECONDS = 2.0


@dataclass(frozen=True)
class RevisionPlan:
    """What to redo for one rejection, and what to tell the reviewer.

    ``route`` names the graph node to re-enter: ``optimize`` regenerates
    metadata against the existing render, ``render`` rebuilds the video, and
    ``end`` means the reason cannot be acted on and the run should stop.
    ``brief`` is set only when the plan edited it.
    """

    route: str
    brief: CreativeBrief | None
    summary: str


def plan_revision(
    brief: CreativeBrief,
    reason: FeedbackCategory,
    *,
    feedback: str | None,
) -> RevisionPlan:
    """Map a reviewer's reason onto the narrowest repair that can serve it."""

    if reason is FeedbackCategory.BAD_METADATA:
        return RevisionPlan(
            route="optimize",
            brief=None,
            summary="regenerating the title, caption and hashtags",
        )
    if reason is FeedbackCategory.SOURCE_WATERMARK:
        # The brief is right; the renderer now has intervals it did not have.
        return RevisionPlan(
            route="render",
            brief=None,
            summary="re-rendering with the creator's mark removed",
        )
    if reason is FeedbackCategory.TOO_LONG:
        return _plan_trim(brief)
    return RevisionPlan(
        route="end",
        brief=None,
        summary="that reason needs a re-cut, which is not available yet",
    )


def _plan_trim(brief: CreativeBrief) -> RevisionPlan:
    """Shorten the edit from the tail, never breaching the duration rule."""

    total = sum(clip.duration_seconds for clip in brief.clips)
    target = max(MIN_TARGET_RENDER_SECONDS, total * (1.0 - _TRIM_FRACTION))
    excess = total - target
    if excess <= 0:
        return RevisionPlan(
            route="end",
            brief=None,
            summary="already at the minimum length",
        )

    trimmed: list[VideoEditClip] = list(brief.clips)
    for index in range(len(trimmed) - 1, -1, -1):
        if excess <= 0:
            break
        clip = trimmed[index]
        available = clip.duration_seconds - _MIN_CLIP_SECONDS
        take = min(available, excess)
        if take <= 0:
            continue
        trimmed[index] = clip.model_copy(update={"end_time": clip.end_time - take})
        excess -= take

    new_total = sum(clip.duration_seconds for clip in trimmed)
    if new_total >= total or not (
        MIN_TARGET_RENDER_SECONDS <= new_total <= MAX_TARGET_RENDER_SECONDS
    ):
        return RevisionPlan(
            route="end",
            brief=None,
            summary="already at the minimum length",
        )

    return RevisionPlan(
        route="render",
        brief=brief.model_copy(update={"clips": trimmed}),
        summary=f"{total:.0f}s to {new_total:.0f}s",
    )
```

- [ ] **Step 4: Run test to verify it passes**

Run: `python -m pytest tests/test_brief_revision.py -v`
Expected: PASS, 4 passed.

- [ ] **Step 5: Commit**

```bash
git add services/brief_revision.py tests/test_brief_revision.py
git commit -m "Shorten a rejected edit by arithmetic instead of regeneration"
```

---

### Task 4: The metadata and watermark routes

**Files:**
- Test: `tests/test_brief_revision.py`

- [ ] **Step 1: Write the failing test**

Append to `tests/test_brief_revision.py`:

```python
import pytest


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
    plan = plan_revision(
        _brief((0, 30)), FeedbackCategory.BAD_METADATA, feedback="title is clickbait"
    )

    assert plan.brief is None
    assert plan.route == "optimize"


@pytest.mark.parametrize(
    "reason",
    [
        FeedbackCategory.WEAK_MOMENT,
        FeedbackCategory.BORING_SOURCE,
        FeedbackCategory.WEAK_HOOK,
        FeedbackCategory.OTHER,
    ],
)
def test_phase_two_reasons_end_the_run_rather_than_pretending(reason) -> None:
    plan = plan_revision(_brief((0, 30)), reason, feedback=None)

    assert plan.route == "end"
    assert plan.brief is None
```

- [ ] **Step 2: Run test to verify it fails or passes**

Run: `python -m pytest tests/test_brief_revision.py -v`
Expected: PASS — Task 3 already implemented these branches. If any fail, fix `plan_revision`, not the test.

- [ ] **Step 3: Commit**

```bash
git add tests/test_brief_revision.py
git commit -m "Pin every reason to the repair it is allowed to trigger"
```

---

### Task 5: The reason keyboard

**Files:**
- Modify: `services/reviewer_feedback.py:73-105` (`TelegramReviewOutcome`)
- Modify: `services/telegram.py:308-338` (`_reply_markup`), `services/telegram.py:400-470` (callback branch)
- Test: `tests/test_telegram.py`

- [ ] **Step 1: Write the failing test**

Append to `tests/test_telegram.py`:

```python
from services.reviewer_feedback import FeedbackCategory
from services.telegram import HumanApprovalService, REJECT_REASONS


def test_reject_reasons_cover_only_actionable_categories() -> None:
    assert REJECT_REASONS == (
        (FeedbackCategory.BAD_METADATA, "Bad title/caption"),
        (FeedbackCategory.TOO_LONG, "Too long"),
        (FeedbackCategory.SOURCE_WATERMARK, "Watermark visible"),
        (FeedbackCategory.OTHER, "Other"),
    )


def test_the_reason_keyboard_is_keyed_by_the_same_approval_id() -> None:
    markup = HumanApprovalService._reason_markup("abc123")

    buttons = [button for row in markup["inline_keyboard"] for button in row]
    assert [button["callback_data"] for button in buttons] == [
        "reason:bad_metadata:abc123",
        "reason:too_long:abc123",
        "reason:source_watermark:abc123",
        "reason:other:abc123",
    ]


def test_the_reason_keyboard_is_not_offered_when_no_rounds_remain() -> None:
    markup = HumanApprovalService._reason_markup("abc123", rounds_remaining=0)

    assert markup is None
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python -m pytest tests/test_telegram.py -k reason -v`
Expected: FAIL with `ImportError: cannot import name 'REJECT_REASONS'`.

- [ ] **Step 3: Add the reason field to the outcome**

In `services/reviewer_feedback.py`, add to `TelegramReviewOutcome` after `categories`:

```python
    reason: FeedbackCategory | None = Field(
        default=None,
        description=(
            "Reviewer-selected rejection reason. Authoritative over anything "
            "classify_feedback infers from the accompanying text."
        ),
    )
```

- [ ] **Step 4: Add the keyboard**

In `services/telegram.py`, at module level:

```python
# Only reasons phase one can actually act on are offered. A button that files a
# reason nothing repairs is worse than no button: it reads as a promise.
REJECT_REASONS: tuple[tuple[FeedbackCategory, str], ...] = (
    (FeedbackCategory.BAD_METADATA, "Bad title/caption"),
    (FeedbackCategory.TOO_LONG, "Too long"),
    (FeedbackCategory.SOURCE_WATERMARK, "Watermark visible"),
    (FeedbackCategory.OTHER, "Other"),
)
```

And as a static method on `HumanApprovalService`, beside `_reply_markup`:

```python
    @staticmethod
    def _reason_markup(
        approval_id: str,
        rounds_remaining: int = 1,
    ) -> dict[str, Any] | None:
        """Reason keyboard shown after Reject, keyed by the same approval id.

        Returns ``None`` when no revision rounds remain: asking for a reason
        that cannot be acted on would be a promise the loop cannot keep.
        """

        if rounds_remaining <= 0:
            return None
        return {
            "inline_keyboard": [
                [{"text": label, "callback_data": f"reason:{category.value}:{approval_id}"}]
                for category, label in REJECT_REASONS
            ]
        }
```

- [ ] **Step 5: Run test to verify it passes**

Run: `python -m pytest tests/test_telegram.py -k reason -v`
Expected: PASS, 3 passed.

- [ ] **Step 6: Commit**

```bash
git add services/reviewer_feedback.py services/telegram.py tests/test_telegram.py
git commit -m "Let the reviewer name the reason instead of the code guessing it"
```

---

### Task 6: Collecting the reason in the review loop

**Files:**
- Modify: `services/telegram.py:400-470` (the callback branch inside `_wait_for_review`)
- Test: `tests/test_telegram.py`

- [ ] **Step 1: Write the failing test**

Append to `tests/test_telegram.py`. Follow the existing update-feeding helper in this module — locate it with `grep -n "def _service\|getUpdates" tests/test_telegram.py` and reuse it rather than inventing a new transport fake.

```python
@pytest.mark.asyncio
async def test_reject_asks_for_a_reason_before_it_terminates(monkeypatch) -> None:
    """Reject alone is no longer a decision; the reason completes it."""

    service, feed = _review_service(monkeypatch)
    feed(_callback("reject:abc123"))
    feed(_callback("reason:too_long:abc123"))

    outcome = await service._wait_for_review(
        "abc123", details_message_id=11, summary_message_id=None
    )

    assert outcome.approved is False
    assert outcome.reason is FeedbackCategory.TOO_LONG


@pytest.mark.asyncio
async def test_the_reason_button_outranks_the_classifier(monkeypatch) -> None:
    """The reviewer knows why they rejected; prose is only a hint."""

    service, feed = _review_service(monkeypatch)
    feed(_reply("the watermark is all over this"))
    feed(_callback("reject:abc123"))
    feed(_callback("reason:too_long:abc123"))

    outcome = await service._wait_for_review(
        "abc123", details_message_id=11, summary_message_id=None
    )

    assert outcome.reason is FeedbackCategory.TOO_LONG
    assert outcome.feedback_text == "the watermark is all over this"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python -m pytest tests/test_telegram.py -k reason -v`
Expected: FAIL — `reject:` currently returns immediately with `reason` unset.

- [ ] **Step 3: Implement**

In `_wait_for_review`, replace the line `approved = data.startswith("approve:")` and the block that follows it. Approve keeps terminating immediately; reject now shows the reason keyboard and continues the loop, and a `reason:` press terminates.

```python
                if data.startswith("reject:"):
                    reason_markup = self._reason_markup(
                        approval_id, rounds_remaining=rounds_remaining
                    )
                    if reason_markup is None:
                        # No rounds left: reject stays terminal.
                        await self._finalize_review_message(
                            callback_message, approved=False
                        )
                        return TelegramReviewOutcome(
                            approved=False,
                            feedback_text=feedback_text,
                            categories=categories,
                        )
                    if callback_query_id:
                        await self._answer_callback_query(
                            callback_query_id=str(callback_query_id),
                            text="Why?",
                        )
                    await self._replace_inline_keyboard(callback_message, reason_markup)
                    continue

                if data.startswith("reason:"):
                    _prefix, raw_reason, _identifier = data.split(":", 2)
                    reason = FeedbackCategory(raw_reason)
                    if callback_query_id:
                        await self._answer_callback_query(
                            callback_query_id=str(callback_query_id),
                            text="Rejected",
                        )
                    await self._finalize_review_message(callback_message, approved=False)
                    return TelegramReviewOutcome(
                        approved=False,
                        feedback_text=feedback_text,
                        categories=categories,
                        reason=reason,
                    )

                approved = data.startswith("approve:")
```

Extract the existing caption-editing block (`services/telegram.py:429-458`) into `_finalize_review_message(callback_message, *, approved)` so both the reject-terminal and reason paths reuse it verbatim rather than duplicating it. Add `_replace_inline_keyboard(message, markup)` alongside the existing `_clear_inline_keyboard`, differing only in sending `markup` instead of `{"inline_keyboard": []}`.

Add `rounds_remaining: int = 1` as a keyword parameter on `_wait_for_review` and on `send_for_publish_review`, threading it through from the caller.

- [ ] **Step 4: Run test to verify it passes**

Run: `python -m pytest tests/test_telegram.py -v`
Expected: PASS, whole module green including the pre-existing approval tests.

- [ ] **Step 5: Commit**

```bash
git add services/telegram.py tests/test_telegram.py
git commit -m "Ask why a video was rejected before ending its run"
```

---

### Task 7: The revision node

**Files:**
- Modify: `graph.py` (new `revision_node` after `human_approval_node`; `_route_after_approval` at 2488; edges at 2438-2447)
- Test: `tests/test_revision_loop.py`

- [ ] **Step 1: Write the failing test**

Append to `tests/test_revision_loop.py`:

```python
import pytest

from graph import _route_after_approval, _route_after_revision, revision_node
from services.reviewer_feedback import FeedbackCategory


@pytest.mark.asyncio
async def test_a_reasoned_rejection_routes_into_revision(_rejected_state) -> None:
    assert _route_after_approval(_rejected_state) == "revision"


@pytest.mark.asyncio
async def test_a_reasonless_rejection_still_ends_the_run(_rejected_state) -> None:
    state = _rejected_state.model_copy(update={"revision_reason": None})

    assert _route_after_approval(state) == "end"


@pytest.mark.asyncio
async def test_the_last_round_ends_instead_of_revising(_rejected_state) -> None:
    state = _rejected_state.model_copy(update={"revision_round": 2})

    assert _route_after_approval(state) == "end"


@pytest.mark.asyncio
async def test_too_long_reaches_render_with_a_shorter_brief(_rejected_state) -> None:
    update = await revision_node(_rejected_state)

    assert update["current_stage"] == PipelineStage.REVISING.value
    assert update["revision_round"] == 1
    assert _route_after_revision(_rejected_state.model_copy(update=update)) == "render"


@pytest.mark.asyncio
async def test_bad_metadata_reaches_optimize_without_a_new_render(_rejected_state) -> None:
    state = _rejected_state.model_copy(
        update={"revision_reason": FeedbackCategory.BAD_METADATA}
    )

    update = await revision_node(state)

    assert _route_after_revision(state.model_copy(update=update)) == "optimize"
    assert "active_brief" not in update
```

Add an `_rejected_state` fixture to this module building a `PipelineState` with `approval_status` rejected, `revision_reason=FeedbackCategory.TOO_LONG`, `revision_round=0`, and an `active_brief` of two clips totalling 45s, reusing the `_brief` helper shape from `tests/test_brief_revision.py`.

- [ ] **Step 2: Run test to verify it fails**

Run: `python -m pytest tests/test_revision_loop.py -v`
Expected: FAIL with `ImportError: cannot import name 'revision_node'`.

- [ ] **Step 3: Implement the node**

Add to `graph.py` after `human_approval_node`:

```python
async def revision_node(state: PipelineState) -> dict:
    """Turn a reasoned rejection into the narrowest repair that serves it."""

    state = PipelineState.model_validate(state)
    if state.active_brief is None:
        raise ValueError("revision_node requires state.active_brief")
    if state.revision_reason is None:
        raise ValueError("revision_node requires state.revision_reason")

    plan = plan_revision(
        state.active_brief,
        state.revision_reason,
        feedback=state.revision_feedback,
    )
    update: dict = {
        "current_stage": PipelineStage.REVISING.value,
        "revision_round": state.revision_round + 1,
        "revision_route": plan.route,
        "revision_summary": plan.summary,
        "logs": [
            *state.logs,
            f"Revision {state.revision_round + 1}: {plan.summary}.",
        ],
    }
    if plan.brief is not None:
        update["active_brief"] = plan.brief.model_dump(
            mode="json", exclude_computed_fields=True
        )
    _audit_transition(
        "revision_planned",
        state,
        update,
        {
            "reason": state.revision_reason.value,
            "route": plan.route,
            "round": state.revision_round + 1,
        },
    )
    return update
```

Add `revision_route: str | None` and `revision_summary: str | None` to `PipelineState` alongside the Task 1 fields, and import `plan_revision` from `services.brief_revision` at the top of `graph.py`.

- [ ] **Step 4: Implement the routing**

Replace `_route_after_approval` at `graph.py:2488`:

```python
def _route_after_approval(state: PipelineState) -> str:
    """Continue only after an explicit human approval decision."""

    state = PipelineState.model_validate(state)
    if state.approval_status == ApprovalDecision.APPROVED:
        return "publish"
    settings = get_settings()
    if (
        state.revision_reason is not None
        and state.revision_round < settings.revision_max_rounds
    ):
        return "revision"
    return "end"


def _route_after_revision(state: PipelineState) -> str:
    """Send the planned repair to the narrowest node that can perform it."""

    state = PipelineState.model_validate(state)
    if state.revision_route in {"optimize", "render", "strategy"}:
        return state.revision_route
    return "end"
```

- [ ] **Step 5: Wire the edges**

In `build_graph`, add the node beside the others and replace the approval edge block:

```python
    workflow.add_node("revision", revision_node)

    workflow.add_conditional_edges(
        "approval",
        _route_after_approval,
        {
            "publish": "publish",
            "revision": "revision",
            "end": END,
        },
    )
    workflow.add_conditional_edges(
        "revision",
        _route_after_revision,
        {
            "optimize": "optimize",
            "render": "render",
            "strategy": "strategy",
            "end": END,
        },
    )
```

Every target already routes forward to approval — `optimize` through `publication_options`, `render` through `trend_intelligence` and `optimize`, `strategy` through `render` — so no other edges change.

- [ ] **Step 6: Run test to verify it passes**

Run: `python -m pytest tests/test_revision_loop.py -v`
Expected: PASS, all tests green.

- [ ] **Step 7: Commit**

```bash
git add graph.py models.py tests/test_revision_loop.py
git commit -m "Route a reasoned rejection back into the pipeline"
```

---

### Task 8: The worker loop and the no-op guard

**Files:**
- Modify: `approval_worker.py:180-260` (decision block), `approval_worker.py:355-430` (resume block)
- Test: `tests/test_revision_loop.py`

- [ ] **Step 1: Write the failing test**

Append to `tests/test_revision_loop.py`:

```python
@pytest.mark.asyncio
async def test_an_unchanged_revision_is_never_sent_back(monkeypatch, tmp_path) -> None:
    """A round must not cost a render and a look to deliver the same video."""

    sent: list[str] = []
    worker = _worker_harness(monkeypatch, tmp_path, sent=sent)
    worker.queue_review(approved=False, reason=FeedbackCategory.TOO_LONG)
    worker.freeze_fingerprint()  # graph returns an identical brief and render

    exit_code = await approval_worker.main()

    assert exit_code == 0
    assert len(sent) == 1  # the original review only; no second send
    assert "could not be applied" in worker.last_status_message


@pytest.mark.asyncio
async def test_the_loop_stops_after_the_configured_rounds(monkeypatch, tmp_path) -> None:
    sent: list[str] = []
    worker = _worker_harness(monkeypatch, tmp_path, sent=sent, revision_max_rounds=2)
    worker.queue_review(approved=False, reason=FeedbackCategory.TOO_LONG)
    worker.queue_review(approved=False, reason=FeedbackCategory.TOO_LONG)
    worker.queue_review(approved=False, reason=FeedbackCategory.TOO_LONG)

    await approval_worker.main()

    assert len(sent) == 3  # original plus two revisions, then terminal
```

Build `_worker_harness` on the fakes already used by `tests/test_approval_worker_safety.py`; locate them with `grep -n "def \|monkeypatch.setattr" tests/test_approval_worker_safety.py` and extend rather than duplicate.

- [ ] **Step 2: Run test to verify it fails**

Run: `python -m pytest tests/test_revision_loop.py -k revision -v`
Expected: FAIL — the worker sends once and exits.

- [ ] **Step 3: Implement**

In `approval_worker.py`, wrap the send-decide-resume body in a bounded loop. The reason rides the resume payload so `human_approval_node` can record it:

```python
            for _round in range(settings.revision_max_rounds + 1):
                review_session = await approval_service.send_for_publish_review(
                    video_path=output_path,
                    brief_summary=brief_summary,
                    expected_sha256=content_sha256,
                    publish_target=publish_target,
                    rounds_remaining=settings.revision_max_rounds - _round,
                    revision_summary=revision_summary,
                )
                review = _reject_blocking_feedback(review_session.outcome)
                approved = review.approved
                feedback_record_id = _record_review_feedback(...)

                if approved:
                    _reserve_publish_attempt(...)
                elif _will_render(review.reason):
                    if not _reserve_revision_render(thread_id=args.thread_id):
                        await _send_status_update(
                            settings,
                            "The daily render ceiling is reached, so this "
                            "rejection was recorded without a revision.",
                        )
                        break

                result = await app.ainvoke(
                    Command(
                        resume={
                            "approved": approved,
                            "content_sha256": content_sha256,
                            "approval_sha256": approval_sha256,
                            "reason": review.reason.value if review.reason else None,
                            "feedback_text": review.feedback_text,
                        }
                    ),
                    config=config,
                )

                try:
                    interrupt_payload = await _pending_interrupt_payload(app, config)
                except NoPendingApprovalError:
                    break

                output_path = str(interrupt_payload["output_path"])
                content_sha256 = str(interrupt_payload["content_sha256"])
                approval_sha256 = str(interrupt_payload["approval_sha256"])
                revision_summary = str(interrupt_payload.get("revision_summary") or "")

                fingerprint = revision_fingerprint(
                    brief=interrupt_payload.get("brief"),
                    metadata=interrupt_payload.get("metadata"),
                    content_sha256=content_sha256,
                )
                if fingerprint == previous_fingerprint:
                    await _send_status_update(
                        settings,
                        "That note could not be applied - the revision came back "
                        "unchanged, so nothing was re-sent and the run ended.",
                    )
                    break
                previous_fingerprint = fingerprint
```

Seed `previous_fingerprint` from the first interrupt payload before the loop, and initialise `revision_summary` to `""`. Add to `human_approval_node` the writing of `revision_reason` and `revision_feedback` from the resume payload, and extend `_approval_response_to_bool`'s validation to accept and check the two new keys. Include `brief`, `metadata` and `revision_summary` in the interrupt payload the approval node raises, so the worker can fingerprint without reloading state.

- [ ] **Step 4: Run test to verify it passes**

Run: `python -m pytest tests/test_revision_loop.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add approval_worker.py graph.py tests/test_revision_loop.py
git commit -m "Keep the review open until the video is right or the rounds run out"
```

---

### Task 9: Render budget for revision rounds

**Files:**
- Modify: `approval_worker.py` (beside `_reserve_publish_attempt`, around line 780)
- Test: `tests/test_approval_worker_safety.py`

- [ ] **Step 1: Write the failing test**

Append to `tests/test_approval_worker_safety.py`:

```python
def test_each_revision_render_consumes_one_render_from_the_daily_ceiling(
    monkeypatch, tmp_path
) -> None:
    """Otherwise the ceiling is bypassed: a run reserves one render up front."""

    settings = _budget_settings(monkeypatch, tmp_path, max_daily_renders=2)

    assert approval_worker._reserve_revision_render(thread_id="t", round_index=1)
    assert approval_worker._reserve_revision_render(thread_id="t", round_index=2)
    assert not approval_worker._reserve_revision_render(thread_id="t", round_index=3)


def test_a_metadata_revision_reserves_no_render(monkeypatch, tmp_path) -> None:
    assert approval_worker._will_render(FeedbackCategory.BAD_METADATA) is False
    assert approval_worker._will_render(FeedbackCategory.TOO_LONG) is True
    assert approval_worker._will_render(FeedbackCategory.SOURCE_WATERMARK) is True
    assert approval_worker._will_render(None) is False
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python -m pytest tests/test_approval_worker_safety.py -k revision -v`
Expected: FAIL with `AttributeError: module 'approval_worker' has no attribute '_reserve_revision_render'`.

- [ ] **Step 3: Implement**

```python
def _will_render(reason: FeedbackCategory | None) -> bool:
    """Whether a reason's repair needs the GPU, so budget is reserved for it."""

    return reason in {FeedbackCategory.TOO_LONG, FeedbackCategory.SOURCE_WATERMARK}


def _reserve_revision_render(*, thread_id: str, round_index: int) -> bool:
    """Consume one render from the daily ceiling for a revision round.

    A run reserves a single render before it starts, so revisions would
    otherwise render off the books and the daily ceiling would mean nothing.
    """

    settings = get_settings()
    if not settings.run_budget_enabled:
        return True
    budget = RunBudget(
        settings.run_budget_path,
        DailyCeilings(
            scraper_usd=Decimal(str(settings.run_budget_max_daily_scraper_usd)),
            scraper_runs=settings.run_budget_max_daily_scraper_runs,
            renders=settings.run_budget_max_daily_renders,
            publish_attempts=settings.run_budget_max_daily_publish_attempts,
        ),
    )
    reservation_id = "revision-" + hashlib.sha256(
        f"{thread_id}:{round_index}".encode("utf-8")
    ).hexdigest()
    try:
        reservation = budget.reserve(
            BudgetAmounts(renders=1), reservation_id=reservation_id
        )
    except Exception:  # noqa: BLE001 - a full ceiling is a decision, not a fault
        return False
    budget.commit(reservation.reservation_id)
    return True
```

Narrow the `except Exception` to whatever `RunBudget.reserve` raises on exhaustion — find it with `grep -n "raise" services/run_budget.py` — and let every other exception propagate.

- [ ] **Step 4: Run test to verify it passes**

Run: `python -m pytest tests/test_approval_worker_safety.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add approval_worker.py tests/test_approval_worker_safety.py
git commit -m "Charge a revision render to the day it was spent on"
```

---

### Task 10: Supervisor timeout and documentation

**Files:**
- Modify: `supervisor.py:560-576`
- Modify: `README.md:245` (the "Phone quality feedback" section)
- Test: `tests/test_supervisor.py`

- [ ] **Step 1: Write the failing test**

Append to `tests/test_supervisor.py`:

```python
def test_the_approval_window_covers_every_revision_round(monkeypatch) -> None:
    """One decision's worth of patience is not enough once revisions exist."""

    settings = _supervisor_settings(monkeypatch, revision_max_rounds=2)
    single = supervisor._default_approval_timeout(settings, revision_max_rounds=0)
    looped = supervisor._default_approval_timeout(settings, revision_max_rounds=2)

    assert looped > single * 2
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python -m pytest tests/test_supervisor.py -k approval_window -v`
Expected: FAIL with `AttributeError: no attribute '_default_approval_timeout'`.

- [ ] **Step 3: Implement**

Extract the existing expression at `supervisor.py:563-564` into a named function and scale it:

```python
# A render is the slow part of a revision round, and the pipeline already
# allows itself half an hour for one.
_REVISION_RENDER_ALLOWANCE_SECONDS = 1800.0


def _default_approval_timeout(settings: Any, *, revision_max_rounds: int) -> float:
    """Patience for every decision the reviewer may be asked for, plus the renders.

    Sized for a single decision, this window expires mid-revision and strands a
    thread no later cycle will pick up, because each cycle takes a new thread id.
    """

    per_decision = (
        settings.telegram_approval_timeout_seconds
        + settings.telegram_poll_timeout_seconds
    )
    return (
        per_decision * (revision_max_rounds + 1)
        + _REVISION_RENDER_ALLOWANCE_SECONDS * revision_max_rounds
    )
```

Call it with `revision_max_rounds=settings.revision_max_rounds` where the timeout is currently computed.

- [ ] **Step 4: Run test to verify it passes**

Run: `python -m pytest tests/test_supervisor.py -v`
Expected: PASS.

- [ ] **Step 5: Document the behaviour**

In `README.md`, under "Phone quality feedback", replace the description of rejection with:

```markdown
Rejecting asks why. The reason list covers what the pipeline can actually
repair - a bad title, an edit that runs long, a visible creator mark - and the
button is authoritative rather than inferred from the accompanying text. A bad
title is regenerated without re-rendering; the other two rebuild the video and
come back to the same thread, leading with what changed. Two revision rounds are
allowed per video, after which a rejection is terminal. `REVISION_MAX_ROUNDS=0`
restores plain terminal rejection. A revision that comes back identical is never
sent: the run ends saying the note could not be applied.
```

Add `REVISION_MAX_ROUNDS` to `.env.example` beside the other run-budget keys.

- [ ] **Step 6: Full verification**

Run: `ruff check .`
Expected: `All checks passed!`

Run: `python -m pytest -q`
Expected: all pass, no new skips.

- [ ] **Step 7: Commit**

```bash
git add supervisor.py README.md .env.example tests/test_supervisor.py
git commit -m "Wait long enough for the revisions the loop can now ask for"
```

---

## Self-Review

**Spec coverage.** Reason buttons, Task 5 and 6. Button authoritative over `classify_feedback`, Task 6. Bad metadata to `optimize` with no render, Tasks 3, 4 and 9. Too long trim inside the duration validator, Task 3. Watermark route, Tasks 3 and 4. `brief_revision` pure and separately tested, Tasks 3 and 4. Verification before re-review, Tasks 2 and 8. `revision` node and routing fan-out, Task 7. State and stage, Task 1. Worker loop, Task 8. Render budget, Task 9. Timeout derivation, Task 10. Round cap and terminal cases, Tasks 7 and 8. No reason list on the final round, Task 5.

Deliberately deferred to phase 2 and not covered here: weak hook, weak moment, wrong-clip fallback, `excluded_source_keys` (added in Task 1 but unused until phase 2), and the strategist changes.

**Deviation from the spec, deliberate.** The spec describes verification as comparing the dimension the reason named. This plan uses a fingerprint over brief, metadata and render digest instead, which is uniform across routes and catches no-ops the per-dimension check would miss. The duration check inside `_plan_trim` is retained because it can refuse before a render is spent. Update the spec's verification section to match when this ships.

**Type consistency.** `RevisionPlan.route` is the string `"optimize" | "render" | "strategy" | "end"` throughout, matching `_route_after_revision`'s branch names and the `add_conditional_edges` mapping in Task 7. `plan_revision(brief, reason, *, feedback)` has one signature, used identically in Tasks 3, 4 and 7. `revision_fingerprint(*, brief, metadata, content_sha256)` matches between Tasks 2 and 8. `FeedbackCategory` values in `callback_data` are `category.value`, parsed back with `FeedbackCategory(raw_reason)` in Task 6.

**Known soft spots for the implementer.** Task 6 and Task 8 depend on existing test harnesses in `tests/test_telegram.py` and `tests/test_approval_worker_safety.py` that this plan deliberately reuses rather than reproduces; read them first. Task 1 Step 4 carries a real import-cycle risk between `models` and `services.reviewer_feedback` with a stated fallback. Task 9's exception clause must be narrowed to the concrete exhaustion error.
