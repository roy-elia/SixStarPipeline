"""Tests for private Telegram-to-render review identity links."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import sqlite3

import pytest

from config import Settings
from models import Platform
from services.telegram_review_registry import TelegramReviewLink, TelegramReviewRegistry


def _link() -> TelegramReviewLink:
    return TelegramReviewLink(
        message_id=152,
        thread_id="thread-1",
        render_id="render-1",
        content_sha256="a" * 64,
        approved=True,
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        origin_account="example_creator_b",
        source_id="source-1",
    )


def test_registry_round_trips_review_links_and_cursor(tmp_path) -> None:
    settings = Settings(
        telegram_review_registry_path=tmp_path / "telegram-reviews.sqlite",
        _env_file=None,
    )
    registry = TelegramReviewRegistry.from_settings(settings)

    registry.register(_link())
    stored = registry.get(152)

    expected = _link()
    assert stored is not None
    assert stored.model_copy(update={"created_at": expected.created_at}).model_dump() == expected.model_dump()
    assert registry.cursor() is None

    registry.advance_cursor(17)
    registry.update_status(152, "queued")
    assert registry.get(152).status == "queued"
    registry.update_status(152, "published")

    assert registry.cursor() == 17
    assert registry.get(152).status == "published"
    assert registry.get(999) is None
    with pytest.raises(ValueError, match="not registered"):
        registry.update_status(999, "queued")


def test_registering_a_new_review_supersedes_the_prior_pending_link(tmp_path) -> None:
    registry = _registry(tmp_path)
    registry.register(_link())
    registry.register(
        _link().model_copy(
            update={"message_id": 153, "render_id": "render-revised"}
        )
    )

    assert registry.get(152).status == "superseded"
    assert registry.get(153).status == "pending"


def test_terminal_audit_stage_reconciles_abandoned_and_superseded_links(
    tmp_path,
) -> None:
    registry = _registry(tmp_path)
    registry.register(_link())
    registry.register(
        _link().model_copy(
            update={
                "message_id": 153,
                "render_id": "render-final",
                "status": "rejected",
            }
        )
    )
    with sqlite3.connect(registry.path) as connection:
        connection.execute(
            "UPDATE telegram_review_links SET status = 'pending' WHERE message_id = 152"
        )
    registry.register(
        _link().model_copy(
            update={
                "message_id": 154,
                "thread_id": "abandoned",
                "render_id": "render-abandoned",
            }
        )
    )

    changed = registry.reconcile_terminal_threads(
        {"thread-1": "rejected", "abandoned": "failed", "active": "rendering"}
    )

    assert changed == 2
    assert registry.get(152).status == "superseded"
    assert registry.get(153).status == "rejected"
    assert registry.get(154).status == "failed"


def test_registry_returns_only_same_route_recent_rejections(tmp_path) -> None:
    registry = TelegramReviewRegistry(tmp_path / "telegram-reviews.sqlite")
    rejected = _link().model_copy(
        update={
            "source_platform": Platform.TIKTOK,
            "destination_platform": Platform.YOUTUBE_SHORTS,
            "source_id": "TikTok-123",
            "status": "rejected",
        }
    )
    registry.register(rejected)
    registry.register(
        _link().model_copy(
            update={
                "message_id": 153,
                "source_platform": Platform.TIKTOK,
                "destination_platform": Platform.YOUTUBE_SHORTS,
                "source_id": "published-456",
                "status": "published",
            }
        )
    )

    keys = registry.rejected_source_keys(
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        since=datetime.now(timezone.utc) - timedelta(minutes=1),
    )

    assert keys == {"tiktok:tiktok-123"}
    with pytest.raises(ValueError, match="timezone-aware"):
        registry.rejected_source_keys(
            source_platform=Platform.TIKTOK,
            destination_platform=Platform.YOUTUBE_SHORTS,
            since=datetime(2026, 7, 24),
        )


def _route_link(message_id: int, source_id: str, **update) -> TelegramReviewLink:
    return _link().model_copy(
        update={
            "message_id": message_id,
            "thread_id": f"thread-{message_id}",
            "render_id": f"render-{message_id}",
            "source_platform": Platform.TIKTOK,
            "destination_platform": Platform.YOUTUBE_SHORTS,
            "source_id": source_id,
            **update,
        }
    )


def _refused(registry: TelegramReviewRegistry, *, days: int = 365) -> set[str]:
    return registry.rejected_source_keys(
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        since=datetime.now(timezone.utc) - timedelta(days=days),
    )


def test_a_clip_refused_in_a_revision_round_stays_refused(tmp_path) -> None:
    """"Wrong clip" swaps the footage inside the run. The refused clip's message
    is then superseded by the replacement's, and reading only final statuses
    lost it, so the owner saw it again on the next cycle.
    """

    registry = _registry(tmp_path)
    registry.register(
        _route_link(201, "wrong-clip", thread_id="run-1", approved=False)
    )
    registry.register(
        _route_link(202, "replacement", thread_id="run-1", approved=True)
    )
    registry.update_status(202, "published")

    assert registry.get(201).status == "superseded"
    assert _refused(registry) == {"tiktok:wrong-clip"}


def test_a_clip_approved_after_a_fix_is_not_retired(tmp_path) -> None:
    """A reject for the title is a request to fix the title. When the fixed
    version is approved, the clip's latest word is yes, even if publishing
    then failed and the clip is offered again.
    """

    registry = _registry(tmp_path)
    registry.register(_route_link(301, "fixable", thread_id="run-2", approved=False))
    registry.register(_route_link(302, "fixable", thread_id="run-2", approved=True))
    registry.update_status(302, "failed")

    assert _refused(registry) == set()


def test_a_clip_rejected_on_a_later_run_is_refused_again(tmp_path) -> None:
    registry = _registry(tmp_path)
    registry.register(_route_link(401, "again", approved=True))
    registry.update_status(401, "failed")
    registry.register(_route_link(402, "again", approved=False))
    registry.update_status(402, "rejected")

    assert _refused(registry) == {"tiktok:again"}


def test_rejections_older_than_the_lookback_are_ignored(tmp_path) -> None:
    registry = _registry(tmp_path)
    registry.register(
        _route_link(
            501,
            "old",
            approved=False,
            status="rejected",
            created_at=datetime.now(timezone.utc) - timedelta(days=400),
        )
    )
    registry.register(
        _route_link(
            502,
            "recent",
            approved=False,
            status="rejected",
            created_at=datetime.now(timezone.utc) - timedelta(days=30),
        )
    )

    assert _refused(registry) == {"tiktok:recent"}
    assert _refused(registry, days=7) == set()


def test_a_rejection_on_another_route_does_not_leak(tmp_path) -> None:
    registry = _registry(tmp_path)
    registry.register(
        _route_link(
            601,
            "other-route",
            approved=False,
            status="rejected",
            destination_platform=Platform.TIKTOK,
        )
    )

    assert _refused(registry) == set()


def _registry(tmp_path) -> TelegramReviewRegistry:
    return TelegramReviewRegistry.from_settings(
        Settings(
            telegram_review_registry_path=tmp_path / "telegram-reviews.sqlite",
            _env_file=None,
        )
    )


def _render_link(message_id: int, render_id: str) -> TelegramReviewLink:
    return TelegramReviewLink(
        message_id=message_id,
        thread_id=f"thread-{message_id}",
        render_id=render_id,
        content_sha256=f"{message_id:064x}",
        approved=True,
        status="published",
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
    )


def test_a_short_reference_finds_the_one_render_it_names(tmp_path) -> None:
    """Operators type six characters off a notification, not a full render id."""

    registry = _registry(tmp_path)
    registry.register(_render_link(1, "remotion-a1b2c3d4e5f6"))
    registry.register(_render_link(2, "remotion-999999999999"))

    found = registry.links_by_render_reference("a1b2c3")

    assert [link.render_id for link in found] == ["remotion-a1b2c3d4e5f6"]


def test_a_reference_matching_two_renders_returns_both_to_be_refused(tmp_path) -> None:
    """Acting on the wrong video is worse than asking which one was meant."""

    registry = _registry(tmp_path)
    registry.register(_render_link(1, "remotion-aaaaaa111111"))
    registry.register(_render_link(2, "remotion-aaaaaa222222"))

    assert len(registry.links_by_render_reference("aaaaaa")) == 2


def test_an_exact_render_id_is_not_shadowed_by_a_substring_match(tmp_path) -> None:
    registry = _registry(tmp_path)
    registry.register(_render_link(1, "remotion-abc123"))
    registry.register(_render_link(2, "remotion-abc1234567"))

    found = registry.links_by_render_reference("remotion-abc123")

    assert [link.render_id for link in found] == ["remotion-abc123"]


def test_an_unknown_reference_finds_nothing(tmp_path) -> None:
    assert _registry(tmp_path).links_by_render_reference("nothere") == []


def test_a_command_request_is_recorded_until_something_consumes_it(tmp_path) -> None:
    registry = _registry(tmp_path)

    request_id = registry.record_request(
        {"action": "search_videos", "query": "alcaraz backhand"}
    )
    pending = registry.pending_requests()

    assert [row["action"] for row in pending] == ["search_videos"]
    assert pending[0]["query"] == "alcaraz backhand"

    registry.mark_request_consumed(request_id)

    assert registry.pending_requests() == []


def test_a_draft_is_its_own_review_status(tmp_path) -> None:
    """A draft is not a publication, and the card must not claim it is.

    Only the creator can turn a TikTok draft into a post, so recording it as
    'published' credits the review with an audience the video does not have.
    """

    settings = Settings(
        telegram_review_registry_path=tmp_path / "telegram-reviews.sqlite",
        _env_file=None,
    )
    registry = TelegramReviewRegistry.from_settings(settings)
    registry.register(_link())

    registry.update_status(152, "drafted")

    assert registry.get(152).status == "drafted"


def test_an_unknown_review_status_is_still_refused(tmp_path) -> None:
    settings = Settings(
        telegram_review_registry_path=tmp_path / "telegram-reviews.sqlite",
        _env_file=None,
    )
    registry = TelegramReviewRegistry.from_settings(settings)
    registry.register(_link())

    with pytest.raises(ValueError, match="unsupported"):
        registry.update_status(152, "delivered")


def test_legacy_superseded_review_rows_remain_readable(tmp_path) -> None:
    registry = _registry(tmp_path)
    registry.register(_link())

    registry.update_status(152, "superseded")

    assert registry.get(152).status == "superseded"


def test_cursor_never_moves_backwards(tmp_path) -> None:
    """The offset is shared by two poll consumers, so it may only advance.

    Telegram deletes every update below the offset it is handed. Rewinding
    cannot recover them, and only makes the surviving consumer re-handle work it
    already did, so the store refuses the move rather than trusting its callers.
    """

    registry = TelegramReviewRegistry(tmp_path / "telegram-reviews.sqlite")
    registry.advance_cursor(900)

    registry.advance_cursor(400)

    assert registry.cursor() == 900

    registry.advance_cursor(901)
    assert registry.cursor() == 901


def test_attention_summary_separates_stale_pending_reviews(tmp_path) -> None:
    registry = _registry(tmp_path)
    now = datetime(2026, 9, 11, 12, 0, tzinfo=timezone.utc)
    registry.register(
        _link().model_copy(update={"created_at": now - timedelta(days=2)})
    )
    registry.register(
        _link().model_copy(
            update={
                "message_id": 153,
                "thread_id": "thread-2",
                "render_id": "render-2",
                "content_sha256": "b" * 64,
                "status": "drafted",
                "created_at": now - timedelta(hours=2),
            }
        )
    )

    summary = registry.attention_summary(now=now)

    assert summary == {"pending": 1, "stale_pending": 1, "drafted": 1}
    assert [link.status for link in registry.attention_links()] == [
        "drafted",
        "pending",
    ]


def test_pending_expiration_is_a_preview_until_explicitly_applied(tmp_path) -> None:
    registry = _registry(tmp_path)
    now = datetime(2026, 9, 11, 12, 0, tzinfo=timezone.utc)
    registry.register(
        _link().model_copy(update={"created_at": now - timedelta(days=2)})
    )

    preview = registry.expire_pending_before(now - timedelta(days=1))
    assert [link.message_id for link in preview] == [152]
    assert registry.get(152).status == "pending"

    registry.expire_pending_before(now - timedelta(days=1), apply=True)
    assert registry.get(152).status == "expired"


def test_transport_health_tracks_failure_streak_and_recovery(tmp_path) -> None:
    registry = _registry(tmp_path)
    now = datetime(2026, 9, 11, 12, 0, tzinfo=timezone.utc)

    registry.record_transport_failure("connecterror", now=now)
    registry.record_transport_failure(
        "readtimeout",
        now=now + timedelta(minutes=1),
    )
    failed = registry.transport_health()
    assert failed["consecutive_failures"] == 2
    assert failed["reason_code"] == "readtimeout"

    registry.record_transport_success(now=now + timedelta(minutes=2))
    recovered = registry.transport_health()
    assert recovered["consecutive_failures"] == 0
    assert recovered["reason_code"] == "ready"
    assert recovered["last_successful_poll_at"] is not None

    first_success = recovered["last_successful_poll_at"]
    registry.record_transport_success(now=now + timedelta(minutes=2, seconds=10))
    assert registry.transport_health()["last_successful_poll_at"] == first_success

    registry.record_transport_success(now=now + timedelta(minutes=3, seconds=1))
    assert registry.transport_health()["last_successful_poll_at"] != first_success
