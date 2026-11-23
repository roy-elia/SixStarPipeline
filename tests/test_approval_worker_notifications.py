"""Tests that completion updates carry the video, the reason and a next step."""

from __future__ import annotations

import approval_worker
from services.telegram_format import Severity, render_event


RENDER_ID = "remotion-a1b2c3d4e5f6"


def _event(**kwargs: object):
    params: dict[str, object] = {
        "result": {},
        "approved": True,
        "current_stage": "published",
        "render_id": RENDER_ID,
    }
    params.update(kwargs)
    return approval_worker._completion_status_event(**params)


def test_a_publication_reads_as_a_success_against_a_named_video() -> None:
    event = _event(
        result={"published_urls": {"youtube_shorts": "https://youtu.be/abc"}},
    )

    assert event.severity is Severity.SUCCESS
    assert event.video_id == "a1b2c3"
    assert "https://youtu.be/abc" in (event.reason or "")


def test_a_failure_after_approval_says_why_and_what_to_type_next() -> None:
    """This is the message that wakes somebody up; it has to be actionable."""

    event = _event(current_stage="failed")

    assert event.severity is Severity.FAILURE
    assert event.reason
    assert "a1b2c3" in (event.hint or "")


def test_a_rejection_is_not_dressed_up_as_a_failure() -> None:
    """Rejecting is the reviewer working as intended, not an incident."""

    event = _event(approved=False, current_stage="rejected")

    assert event.severity is not Severity.FAILURE
    assert "nothing was published" in (event.reason or "").casefold()


def test_a_stage_that_is_neither_published_nor_failed_still_names_itself() -> None:
    event = _event(current_stage="publishing")

    assert "publishing" in (event.reason or "")


def test_a_missing_render_id_leaves_the_video_unnamed_rather_than_guessed() -> None:
    event = _event(render_id="")

    assert event.video_id is None


def test_the_rendered_success_message_stays_inside_the_length_budget() -> None:
    rendered = render_event(
        _event(result={"published_urls": {"youtube_shorts": "https://youtu.be/abc"}})
    )

    assert rendered.exceeds_target is False


def test_a_published_url_is_escaped_on_its_way_into_the_message() -> None:
    rendered = render_event(
        _event(result={"published_urls": {"youtube_shorts": "https://x/<script>"}})
    )

    assert "<script>" not in rendered.text
