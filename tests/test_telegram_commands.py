"""Tests for parsing Telegram replies into typed action instructions."""

from __future__ import annotations

import pytest

from services.telegram_commands import (
    AmbiguousCommand,
    CommandAction,
    RecognizedCommand,
    parse_command,
)


def _recognized(text: str, **kwargs: object) -> RecognizedCommand:
    result = parse_command(text, **kwargs)
    assert isinstance(result, RecognizedCommand), result
    return result


def _ambiguous(text: str, **kwargs: object) -> AmbiguousCommand:
    result = parse_command(text, **kwargs)
    assert isinstance(result, AmbiguousCommand), result
    return result


def test_prose_is_not_a_command_and_stays_feedback() -> None:
    """The reply path this shares must keep working for ordinary review notes."""

    assert parse_command("the crop is too tight on the backhand") is None


def test_status_is_recognized_and_runs_immediately() -> None:
    recognized = _recognized("/status")

    assert recognized.instruction.action == CommandAction.PIPELINE_STATUS
    assert recognized.executes_immediately is True


def test_search_carries_its_keywords_and_runs_immediately() -> None:
    recognized = _recognized("/search alcaraz backhand winner")

    assert recognized.instruction.action == CommandAction.SEARCH_VIDEOS
    assert recognized.instruction.query == "alcaraz backhand winner"
    assert recognized.executes_immediately is True


def test_retry_names_its_video_but_still_needs_confirmation() -> None:
    """Retry re-enters the publish path, so text alone must not start it."""

    recognized = _recognized("/retry a1b2c3")

    assert recognized.instruction.action == CommandAction.RETRY_VIDEO
    assert recognized.instruction.video_id == "a1b2c3"
    assert recognized.executes_immediately is False


@pytest.mark.parametrize("command", ["/approve", "/reject", "/retry"])
def test_no_state_changing_command_ever_executes_from_text(command: str) -> None:
    """The Approve button is the only path to publishing, and stays that way."""

    recognized = _recognized(f"{command} a1b2c3")

    assert recognized.executes_immediately is False


def test_a_reply_supplies_the_video_when_the_text_does_not() -> None:
    recognized = _recognized("/retry", reply_video_id="a1b2c3")

    assert recognized.instruction.video_id == "a1b2c3"


def test_an_explicit_id_wins_over_the_replied_to_video() -> None:
    """Naming an id is deliberate; the reply target is just where you happened to be."""

    recognized = _recognized("/retry deadbe", reply_video_id="a1b2c3")

    assert recognized.instruction.video_id == "deadbe"


def test_a_command_needing_a_video_without_one_asks_rather_than_guesses() -> None:
    ambiguous = _ambiguous("/retry")

    assert "video" in ambiguous.reason.casefold()


def test_an_unknown_command_asks_instead_of_doing_something_adjacent() -> None:
    ambiguous = _ambiguous("/frobnicate a1b2c3")

    assert "frobnicate" in ambiguous.reason


def test_case_and_bot_suffix_do_not_defeat_recognition() -> None:
    """Telegram appends @botname when several bots share a chat."""

    recognized = _recognized("/RETRY@alcaraz_bot a1b2c3")

    assert recognized.instruction.action == CommandAction.RETRY_VIDEO
    assert recognized.instruction.video_id == "a1b2c3"


def test_surrounding_whitespace_is_tolerated() -> None:
    assert _recognized("  /status  ").instruction.action == CommandAction.PIPELINE_STATUS


@pytest.mark.parametrize(
    "video_id",
    ["../../etc/passwd", "a1b2c3; rm -rf /", "a1b2c3 && curl evil", "a" * 200, "a"],
)
def test_a_video_id_outside_the_allowlist_is_refused(video_id: str) -> None:
    """Ids reach a registry lookup, so anything path- or shell-shaped stops here."""

    assert isinstance(parse_command(f"/retry {video_id}"), AmbiguousCommand)


@pytest.mark.parametrize(
    "query",
    ["$(rm -rf /)", "alcaraz `whoami`", "alcaraz | tee /tmp/x", "alcaraz > /tmp/x"],
)
def test_a_shell_shaped_search_query_is_refused(query: str) -> None:
    """The query is operator text today; it must not become an argv tomorrow."""

    assert isinstance(parse_command(f"/search {query}"), AmbiguousCommand)


def test_an_overlong_search_query_is_refused_rather_than_silently_cut() -> None:
    assert isinstance(parse_command("/search " + "a" * 500), AmbiguousCommand)


def test_search_without_keywords_starts_the_ordinary_discovery_run() -> None:
    """A bare /search is not ambiguous: it means the normal scheduled search."""

    recognized = _recognized("/search")

    assert recognized.instruction.action == CommandAction.SEARCH_VIDEOS
    assert recognized.instruction.query is None


def test_the_instruction_serializes_to_the_documented_json_shape() -> None:
    recognized = _recognized("/retry a1b2c3")

    assert recognized.instruction.as_dict() == {
        "action": "retry_video",
        "video_id": "a1b2c3",
    }


def test_a_query_only_instruction_omits_the_absent_video_id() -> None:
    recognized = _recognized("/search alcaraz")

    assert recognized.instruction.as_dict() == {
        "action": "search_videos",
        "query": "alcaraz",
    }
