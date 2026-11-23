"""Tests for the compact Telegram notification formatter."""

from __future__ import annotations

from datetime import datetime, timezone

from services.telegram_format import (
    NOTIFICATION_TARGET_LENGTH,
    TELEGRAM_MESSAGE_LIMIT,
    NotificationEvent,
    Severity,
    escape_html,
    render_event,
)


def test_escape_html_neutralizes_the_three_markup_characters() -> None:
    """Only &, < and > can break Telegram's HTML parser, and all three must go.

    An unescaped '<' in an exception string is enough for Telegram to reject the
    whole message, which would silently drop an operational alert.
    """

    assert escape_html("a < b & c > d") == "a &lt; b &amp; c &gt; d"


def test_failure_renders_a_labeled_reason_and_video_line() -> None:
    event = NotificationEvent(
        title="Publish failed",
        severity=Severity.FAILURE,
        reason="YouTube quota exceeded",
        video_id="a1b2c3",
        video_title="Alcaraz vs Sinner",
        occurred_at=datetime(2026, 8, 12, 19, 42, tzinfo=timezone.utc),
    )

    rendered = render_event(event)

    assert "<b>[ERROR] Publish failed</b>" in rendered.text
    assert "a1b2c3" in rendered.text
    assert "Alcaraz vs Sinner" in rendered.text
    assert "<b>Problem:</b> YouTube quota exceeded" in rendered.text
    assert "19:42" in rendered.text


def test_a_failure_without_a_reason_says_so_instead_of_inventing_one() -> None:
    """A failure whose cause was not supplied must read as missing, not absent.

    Dropping the line entirely would make a reasonless failure look identical to
    one nobody bothered to explain.
    """

    event = NotificationEvent(
        title="Publish failed",
        severity=Severity.FAILURE,
        video_id="a1b2c3",
    )

    rendered = render_event(event)

    assert "<b>Problem:</b> [MISSING: problem]" in rendered.text


def test_a_typical_failure_fits_the_two_hundred_character_budget() -> None:
    event = NotificationEvent(
        title="Publish failed",
        severity=Severity.FAILURE,
        reason="YouTube quota exceeded",
        video_id="a1b2c3",
        video_title="Alcaraz vs Sinner",
        occurred_at=datetime(2026, 8, 12, 19, 42, tzinfo=timezone.utc),
        hint="/retry a1b2c3",
    )

    rendered = render_event(event)

    assert rendered.visible_length <= NOTIFICATION_TARGET_LENGTH
    assert rendered.exceeds_target is False


def test_an_over_long_reason_is_kept_whole_and_flagged_not_truncated() -> None:
    """The conflict rule: required content wins over the length target.

    Cutting a 300-character stack trace in half is what makes an alert useless,
    so the reason survives intact and the caller learns the budget was blown.
    """

    reason = "connection reset by peer while uploading segment " * 6

    event = NotificationEvent(
        title="Publish failed",
        severity=Severity.FAILURE,
        reason=reason,
        video_id="a1b2c3",
    )

    rendered = render_event(event)

    assert reason.strip() in rendered.text
    assert rendered.exceeds_target is True
    assert rendered.visible_length > NOTIFICATION_TARGET_LENGTH


def test_optional_context_is_dropped_before_the_budget_is_blown() -> None:
    """Trimming starts with the parts nobody needs to diagnose the failure."""

    event = NotificationEvent(
        title="Publish failed",
        severity=Severity.FAILURE,
        reason="x" * 150,
        video_id="a1b2c3",
        video_title="a long human readable title that is pure context",
        occurred_at=datetime(2026, 8, 12, 19, 42, tzinfo=timezone.utc),
        hint="/retry a1b2c3",
    )

    rendered = render_event(event)

    assert "x" * 150 in rendered.text
    assert "a1b2c3" in rendered.text
    assert "a long human readable title" not in rendered.text
    assert rendered.exceeds_target is False


def test_a_hostile_reason_cannot_inject_telegram_markup() -> None:
    """Reason text reaches here from exceptions and reviewer replies alike."""

    event = NotificationEvent(
        title="Publish failed",
        severity=Severity.FAILURE,
        reason="<b>fake</b> & <a href='http://evil'>click</a>",
        video_id="a1b2c3",
    )

    rendered = render_event(event)

    assert "<b>fake</b>" not in rendered.text
    assert "<a href" not in rendered.text
    assert "&lt;b&gt;fake&lt;/b&gt;" in rendered.text


def test_success_and_failure_do_not_look_alike_at_a_glance() -> None:
    common = {"title": "Publish", "video_id": "a1b2c3", "reason": "done"}

    success = render_event(NotificationEvent(severity=Severity.SUCCESS, **common))
    failure = render_event(NotificationEvent(severity=Severity.FAILURE, **common))

    assert success.text.splitlines()[0] != failure.text.splitlines()[0]
    assert "[PIPELINE UPDATE]" in success.text
    assert "[ERROR]" in failure.text


def test_a_reason_past_telegrams_ceiling_is_cut_and_reported_as_cut() -> None:
    """4096 is Telegram's hard limit, so here truncation is the only option.

    exceeds_target means "longer than we wanted"; truncated means "content was
    lost", and a caller that wants to log the full reason needs to tell them
    apart.
    """

    event = NotificationEvent(
        title="Publish failed",
        severity=Severity.FAILURE,
        reason="z" * 5000,
    )

    rendered = render_event(event)

    assert len(rendered.text) <= TELEGRAM_MESSAGE_LIMIT
    assert rendered.truncated is True
    assert rendered.exceeds_target is True


def test_escaping_expansion_cannot_push_a_message_past_the_ceiling() -> None:
    """Each '&' becomes five characters, so the cap must be applied after escaping."""

    event = NotificationEvent(
        title="Publish failed",
        severity=Severity.FAILURE,
        reason="&" * 2000,
    )

    rendered = render_event(event)

    assert len(rendered.text) <= TELEGRAM_MESSAGE_LIMIT


def test_a_message_that_fits_is_not_marked_truncated() -> None:
    event = NotificationEvent(
        title="Published",
        severity=Severity.SUCCESS,
        video_id="a1b2c3",
    )

    assert render_event(event).truncated is False


def test_a_success_detail_is_labeled_as_an_update() -> None:

    rendered = render_event(
        NotificationEvent(
            title="Published",
            severity=Severity.SUCCESS,
            reason="https://youtu.be/abc",
            video_id="a1b2c3",
        )
    )

    assert "<b>Update:</b>" in rendered.text
    assert "Problem:" not in rendered.text
    assert "https://youtu.be/abc" in rendered.plain


def test_a_failure_labels_the_problem() -> None:

    rendered = render_event(
        NotificationEvent(
            title="Publish failed",
            severity=Severity.FAILURE,
            reason="quota exceeded",
        )
    )

    assert "<b>Problem:</b> quota exceeded" in rendered.text


def test_an_actionable_event_uses_distinct_stage_impact_and_next_lines() -> None:
    rendered = render_event(
        NotificationEvent(
            title="Render failed",
            severity=Severity.FAILURE,
            reason="The renderer timed out.",
            stage="Rendering",
            impact="No video was sent for approval.",
            next_step="The pipeline will try another source next cycle.",
        )
    )

    assert "<b>Stage:</b> Rendering" in rendered.text
    assert "<b>Impact:</b> No video was sent for approval." in rendered.text
    assert "<b>Next:</b> The pipeline will try another source next cycle." in rendered.text


def test_repeated_event_summarizes_occurrences_without_repeating_the_body() -> None:
    rendered = render_event(
        NotificationEvent(
            title="Discovery failed",
            severity=Severity.FAILURE,
            reason="The source could not be reached.",
            occurrences=4,
        )
    )

    assert rendered.plain.count("The source could not be reached.") == 1
    assert "Seen 4 times in this window" in rendered.plain
