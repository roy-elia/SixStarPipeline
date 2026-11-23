"""Tests for turning a parsed Telegram command into a reply and a record."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from config import Settings
from models import Platform
from services.publish_ledger import PublishLedger
from services.telegram_command_runner import respond_to_command
from services.telegram_review_registry import TelegramReviewLink, TelegramReviewRegistry


NOW = datetime(2026, 8, 10, 9, 0, tzinfo=timezone.utc)


@pytest.fixture()
def stores(tmp_path):
    settings = Settings(
        telegram_review_registry_path=tmp_path / "telegram-reviews.sqlite",
        publish_ledger_path=tmp_path / "publish_ledger.sqlite",
        candidate_queue_path=tmp_path / "candidate_queue.sqlite",
        mock_mode=True,
        _env_file=None,
    )
    return (
        TelegramReviewRegistry.from_settings(settings),
        PublishLedger(settings),
    )


def _link(message_id: int, render_id: str, status: str = "published") -> TelegramReviewLink:
    return TelegramReviewLink(
        message_id=message_id,
        thread_id=f"thread-{message_id}",
        render_id=render_id,
        content_sha256=f"{message_id:064x}",
        approved=status != "rejected",
        status=status,
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
    )


def _respond(stores, text: str, **kwargs):
    registry, ledger = stores
    return respond_to_command(
        text,
        registry=registry,
        ledger=ledger,
        destination_platform=Platform.YOUTUBE_SHORTS,
        now=NOW,
        **kwargs,
    )


def test_ordinary_review_prose_is_left_for_the_feedback_path(stores) -> None:
    assert _respond(stores, "the crop is too tight") is None


def test_help_lists_what_can_actually_be_typed(stores) -> None:
    reply = _respond(stores, "/help")

    assert "/status" in reply.plain
    assert "/search" in reply.plain
    assert "/actions" in reply.plain


def test_actions_lists_only_work_that_still_needs_the_operator(stores) -> None:
    registry, _ledger = stores
    registry.register(
        _link(1, "remotion-a1b2c3d4e5f6", status="pending").model_copy(
            update={"created_at": NOW}
        )
    )
    registry.register(
        _link(2, "remotion-b2c3d4e5f6a7", status="drafted").model_copy(
            update={"created_at": NOW}
        )
    )
    registry.register(_link(3, "remotion-c3d4e5f6a7b8", status="published"))

    reply = _respond(stores, "/actions")

    assert "a1b2c3" in reply.plain
    assert "review" in reply.plain
    assert "b2c3d4" in reply.plain
    assert "TikTok Inbox" in reply.plain
    assert "c3d4e5" not in reply.plain
    assert reply.reply_markup is not None
    buttons = reply.reply_markup["inline_keyboard"][0]
    assert buttons[0]["callback_data"].startswith("tiktok_published:")
    assert buttons[1]["callback_data"].startswith("tiktok_failed:")


@pytest.mark.parametrize(
    ("command", "expected_status"),
    [
        ("/tiktok_published a1b2c3", "success"),
        ("/tiktok_failed a1b2c3", "needs_reconciliation"),
    ],
)
def test_tiktok_handoff_can_be_reconciled_from_operator_command(
    stores,
    command: str,
    expected_status: str,
) -> None:
    registry, ledger = stores
    render_id = "remotion-a1b2c3d4e5f6"
    registry.register(_link(1, render_id, status="drafted"))
    ledger.claim(
        thread_id="thread-1",
        source_platform=Platform.YOUTUBE_SHORTS,
        source_key="youtube:source-1",
        destination_platform=Platform.TIKTOK,
        render_id=render_id,
        content_sha256="a" * 64,
    )
    ledger.mark_drafted(
        "thread-1",
        Platform.TIKTOK,
        render_id,
        "publish-1",
    )

    reply = _respond(stores, command)

    record = ledger.record_for("thread-1", Platform.TIKTOK, render_id)
    assert record is not None
    assert record["status"] == expected_status
    assert registry.get(1).status == (
        "published" if expected_status == "success" else "failed"
    )
    assert "recorded" in reply.plain


def test_report_answers_with_the_one_combined_digest(stores) -> None:
    """One weekly message, not two: reliability and performance in one reply."""

    reply = _respond(stores, "/report")

    assert "Weekly digest" in reply.plain
    assert "What failed" in reply.plain
    assert "Published" in reply.plain


def test_status_names_the_video_and_where_it_got_to(stores) -> None:
    registry, _ledger = stores
    registry.register(_link(1, "remotion-a1b2c3d4e5f6", status="queued"))

    reply = _respond(stores, "/status a1b2c3")

    assert "a1b2c3" in reply.plain
    assert "queued" in reply.plain


def test_an_unknown_video_is_reported_as_unknown_not_as_healthy(stores) -> None:
    reply = _respond(stores, "/status ffffff")

    assert "ffffff" in reply.plain
    assert "no video" in reply.plain.casefold()


def test_an_ambiguous_short_id_asks_which_one_was_meant(stores) -> None:
    """Two matches means the operator gets a question, never a coin flip."""

    registry, _ledger = stores
    registry.register(_link(1, "remotion-aaaaaa111111"))
    registry.register(_link(2, "remotion-aaaaaa222222"))

    reply = _respond(stores, "/status aaaaaa")

    assert "2" in reply.plain
    assert "match" in reply.plain.casefold()


def test_bare_status_summarizes_what_is_waiting(stores) -> None:
    registry, _ledger = stores
    registry.register(_link(1, "remotion-aaaaaa111111", status="pending"))
    registry.register(_link(2, "remotion-bbbbbb222222", status="queued"))

    reply = _respond(stores, "/status")

    assert "pending" in reply.plain.casefold()
    assert "queued" in reply.plain.casefold()


def test_retry_is_recorded_and_answered_with_a_request_to_confirm(stores) -> None:
    """Typing /retry must not itself re-enter the publish path."""

    registry, _ledger = stores
    registry.register(_link(1, "remotion-a1b2c3d4e5f6", status="failed"))

    reply = _respond(stores, "/retry a1b2c3")

    assert "confirm" in reply.plain.casefold()
    assert [row["action"] for row in registry.pending_requests()] == ["retry_video"]


def test_a_state_changing_command_does_not_move_the_video_itself(stores) -> None:
    registry, _ledger = stores
    registry.register(_link(1, "remotion-a1b2c3d4e5f6", status="failed"))

    _respond(stores, "/approve a1b2c3")

    assert registry.get(1).status == "failed"


def test_search_records_the_request_with_its_keywords(stores) -> None:
    registry, _ledger = stores

    reply = _respond(stores, "/search alcaraz backhand")

    pending = registry.pending_requests()
    assert pending[0]["action"] == "search_videos"
    assert pending[0]["query"] == "alcaraz backhand"
    assert "alcaraz backhand" in reply.plain


def test_replying_to_a_review_names_that_video_without_typing_an_id(stores) -> None:
    registry, _ledger = stores
    registry.register(_link(77, "remotion-a1b2c3d4e5f6", status="failed"))

    reply = _respond(stores, "/retry", reply_to_message_id=77)

    assert "a1b2c3" in reply.plain
    assert registry.pending_requests()[0]["video_id"] == "a1b2c3"


def test_a_command_needing_a_video_with_no_id_and_no_reply_asks_for_one(
    stores,
) -> None:
    reply = _respond(stores, "/retry")

    assert "video" in reply.plain.casefold()
    assert registry_is_empty(stores)


def registry_is_empty(stores) -> bool:
    registry, _ledger = stores
    return registry.pending_requests() == []


def test_an_unknown_command_is_answered_rather_than_silently_dropped(stores) -> None:
    reply = _respond(stores, "/frobnicate")

    assert "frobnicate" in reply.plain
    assert registry_is_empty(stores)


def test_a_refused_argument_records_nothing(stores) -> None:
    """A rejected id must not leave a half-formed request behind."""

    reply = _respond(stores, "/retry ../../etc/passwd")

    assert reply is not None
    assert registry_is_empty(stores)


def test_status_shows_requests_still_waiting_on_a_button(stores) -> None:
    """A recorded /retry that nothing surfaces is a black hole, not a queue."""

    registry, _ledger = stores
    registry.register(_link(1, "remotion-a1b2c3d4e5f6", status="failed"))
    _respond(stores, "/retry a1b2c3")

    reply = _respond(stores, "/status")

    assert "retry" in reply.plain.casefold()
    assert "a1b2c3" in reply.plain


def test_status_says_nothing_about_requests_when_there_are_none(stores) -> None:
    reply = _respond(stores, "/status")

    assert "waiting" not in reply.plain.casefold()


def test_a_consumed_request_stops_being_listed(stores) -> None:
    registry, _ledger = stores
    registry.register(_link(1, "remotion-a1b2c3d4e5f6", status="failed"))
    _respond(stores, "/retry a1b2c3")
    registry.mark_request_consumed(registry.pending_requests()[0]["id"])

    reply = _respond(stores, "/status")

    assert "retry" not in reply.plain.casefold()


def test_proposal_commands_list_and_record_decisions(stores, tmp_path) -> None:
    from services.performance_review import (
        PerformanceReviewStore,
        ReviewEvidence,
        ReviewResult,
    )

    settings = Settings(
        performance_review_enabled=True,
        performance_review_ledger_path=tmp_path / "review.sqlite",
        mock_mode=True,
        _env_file=None,
    )
    store = PerformanceReviewStore(settings=settings)
    result = ReviewResult.model_validate(
        {
            "summary": "One sentence summary of the week.",
            "proposals": [
                {
                    "kind": "register_experiment",
                    "change": "Pre-register a hook-wording test.",
                    "expected_effect": "A clearer view of hook effect.",
                    "measure": "Manual 1-5 scores over eight posts.",
                    "evidence_keys": ["reviews.approved"],
                    "minimum_posts": 8,
                }
            ],
        }
    )
    store.add_review(
        evidence=ReviewEvidence(mode="raw_only", facts={"reviews.approved": 3}, video_ids=()),
        result=result,
        model="m",
        cost_usd=0.01,
        created_at=NOW,
    )

    listing = _respond(stores, "/proposals", settings=settings)
    decided = _respond(stores, "/proposal 1 approve", settings=settings)
    again = _respond(stores, "/proposal 1 reject", settings=settings)
    bad = _respond(stores, "/proposal one approve", settings=settings)
    off = _respond(
        stores, "/proposals",
        settings=Settings(mock_mode=True, _env_file=None),
    )

    assert "#1 [register_experiment]" in listing.plain
    assert "Recorded only" in decided.plain
    assert "No undecided proposal #1" in again.plain
    assert "/proposal <number>" in bad.plain
    assert "not enabled" in off.plain
