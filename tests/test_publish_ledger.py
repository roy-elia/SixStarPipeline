"""Transactional publication deduplication tests."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import shutil
import sqlite3
import stat

import pytest

from config import Settings
from models import Platform
from services.publish_ledger import PublishLedger


def _settings(tmp_path) -> Settings:
    return Settings(
        mock_mode=True,
        publish_ledger_path=tmp_path / "publish-ledger.sqlite",
        _env_file=None,
    )


def _claim(ledger: PublishLedger, *, thread_id: str, digest: str) -> dict:
    return ledger.claim(
        thread_id=thread_id,
        source_platform=Platform.TIKTOK,
        source_key="tiktok:source-123",
        destination_platform=Platform.YOUTUBE_SHORTS,
        render_id=f"render-{thread_id}",
        content_sha256=digest,
    )


def test_publish_claim_deduplicates_source_across_threads(tmp_path) -> None:
    ledger = PublishLedger(settings=_settings(tmp_path))
    first = _claim(ledger, thread_id="one", digest="a" * 64)
    second = _claim(ledger, thread_id="two", digest="b" * 64)

    assert first["claimed"] is True
    assert second["claimed"] is False
    assert second["thread_id"] == "one"

    ledger.mark_success(
        thread_id="one",
        platform=Platform.YOUTUBE_SHORTS,
        render_id="render-one",
        url="https://youtube.com/shorts/confirmed",
    )
    assert ledger.successful_source_keys(
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
    ) == {"tiktok:source-123"}


def test_has_successful_post(tmp_path) -> None:
    ledger = PublishLedger(settings=_settings(tmp_path))
    assert ledger.has_successful_post(destination_platform=Platform.YOUTUBE_SHORTS) is False

    _claim(ledger, thread_id="one", digest="a" * 64)
    ledger.mark_success(
        thread_id="one",
        platform=Platform.YOUTUBE_SHORTS,
        render_id="render-one",
        url="https://youtube.com/shorts/confirmed",
    )

    assert ledger.has_successful_post(destination_platform=Platform.YOUTUBE_SHORTS) is True
    assert ledger.has_successful_post(destination_platform=Platform.TIKTOK) is False


def test_publish_context_is_available_for_performance_followup(tmp_path) -> None:
    ledger = PublishLedger(settings=_settings(tmp_path))
    claim = ledger.claim(
        thread_id="performance",
        source_platform=Platform.TIKTOK,
        source_key="tiktok:source-performance",
        destination_platform=Platform.YOUTUBE_SHORTS,
        render_id="render-performance",
        content_sha256="f" * 64,
        origin_account="@TennisCreator",
        source_id="source-performance",
        hook_text="A complete rally turns",
        metadata_title="Alcaraz turns defense into attack",
        duration_seconds=36.5,
    )
    assert claim["origin_account"] == "@TennisCreator"

    ledger.mark_success(
        thread_id="performance",
        platform=Platform.YOUTUBE_SHORTS,
        render_id="render-performance",
        url="https://youtube.com/shorts/VideoId1234",
        publication_id="VideoId1234",
    )
    records = ledger.successful_publications(
        destination_platform=Platform.YOUTUBE_SHORTS
    )

    assert len(records) == 1
    assert records[0]["publication_id"] == "VideoId1234"
    assert records[0]["origin_account"] == "@TennisCreator"
    assert records[0]["duration_seconds"] == 36.5


def test_successful_publish_count_since(tmp_path) -> None:
    ledger = PublishLedger(settings=_settings(tmp_path))

    def _publish(thread_id: str, source_key: str, digest: str, destination: Platform) -> None:
        ledger.claim(
            thread_id=thread_id,
            source_platform=Platform.YOUTUBE_SHORTS,
            source_key=source_key,
            destination_platform=destination,
            render_id=f"render-{thread_id}",
            content_sha256=digest,
        )
        ledger.mark_success(
            thread_id=thread_id,
            platform=destination,
            render_id=f"render-{thread_id}",
            url=f"https://example.com/{thread_id}",
        )

    _publish("t1", "yt:a", "a" * 64, Platform.TIKTOK)
    _publish("t2", "yt:b", "b" * 64, Platform.TIKTOK)
    _publish("y1", "tt:c", "c" * 64, Platform.YOUTUBE_SHORTS)

    midnight = datetime(2000, 1, 1, tzinfo=timezone.utc)
    assert (
        ledger.successful_publish_count(
            destination_platform=Platform.TIKTOK, since=midnight
        )
        == 2
    )
    # A YouTube success is excluded from the TikTok destination count.
    assert (
        ledger.successful_publish_count(
            destination_platform=Platform.YOUTUBE_SHORTS, since=midnight
        )
        == 1
    )
    # A `since` in the far future excludes every prior post.
    future = datetime(2999, 1, 1, tzinfo=timezone.utc)
    assert (
        ledger.successful_publish_count(
            destination_platform=Platform.TIKTOK, since=future
        )
        == 0
    )
    # Naive datetimes are rejected to avoid ambiguous UTC-day math.
    with pytest.raises(ValueError):
        ledger.successful_publish_count(
            destination_platform=Platform.TIKTOK, since=datetime(2000, 1, 1)
        )


def test_latest_successful_publish_at_is_destination_scoped(tmp_path) -> None:
    ledger = PublishLedger(settings=_settings(tmp_path))
    assert (
        ledger.latest_successful_publish_at(
            destination_platform=Platform.YOUTUBE_SHORTS
        )
        is None
    )
    ledger.claim(
        thread_id="latest-success",
        source_platform=Platform.TIKTOK,
        source_key="tiktok:latest-success",
        destination_platform=Platform.YOUTUBE_SHORTS,
        render_id="render-latest-success",
        content_sha256="e" * 64,
    )
    ledger.mark_success(
        "latest-success",
        Platform.YOUTUBE_SHORTS,
        "render-latest-success",
        "https://youtube.example/latest",
    )

    observed = ledger.latest_successful_publish_at(
        destination_platform=Platform.YOUTUBE_SHORTS
    )

    assert observed is not None
    assert observed.tzinfo == timezone.utc


def test_concurrent_publish_claim_has_exactly_one_winner(tmp_path) -> None:
    ledger = PublishLedger(settings=_settings(tmp_path))

    with ThreadPoolExecutor(max_workers=8) as executor:
        records = list(
            executor.map(
                lambda index: _claim(
                    ledger,
                    thread_id=f"thread-{index}",
                    digest="c" * 64,
                ),
                range(8),
            )
        )

    assert sum(record["claimed"] is True for record in records) == 1


def test_reconciliation_retry_requires_explicit_opt_in(tmp_path) -> None:
    ledger = PublishLedger(settings=_settings(tmp_path))
    first = _claim(ledger, thread_id="one", digest="e" * 64)
    assert first["claimed"] is True
    ledger.mark_needs_reconciliation(
        thread_id="one",
        platform=Platform.YOUTUBE_SHORTS,
        render_id="render-one",
        error_message="WriteTimeout",
    )

    blocked = _claim(ledger, thread_id="one", digest="e" * 64)
    assert blocked["claimed"] is False
    reopened = ledger.claim(
        thread_id="one",
        source_platform=Platform.TIKTOK,
        source_key="tiktok:source-123",
        destination_platform=Platform.YOUTUBE_SHORTS,
        render_id="render-one",
        content_sha256="e" * 64,
        allow_reconciliation_retry=True,
    )

    assert reopened["claimed"] is True
    assert reopened["status"] == "in_progress"


def test_stale_in_progress_claim_is_aged_into_reconciliation(tmp_path) -> None:
    ledger = PublishLedger(settings=_settings(tmp_path))
    assert _claim(ledger, thread_id="one", digest="e" * 64)["claimed"] is True

    # A live claim is never swept out from under the worker that owns it.
    assert ledger.recover_stale_claims() == 0
    assert _claim(ledger, thread_id="one", digest="e" * 64)["claimed"] is False

    stale_instant = datetime.now(timezone.utc) + timedelta(hours=2)
    assert ledger.recover_stale_claims(now=stale_instant) == 1
    record = ledger.record_for("one", Platform.YOUTUBE_SHORTS, "render-one")
    assert record["status"] == "needs_reconciliation"

    # Publication still requires the operator's explicit reconciliation retry.
    reopened = ledger.claim(
        thread_id="one",
        source_platform=Platform.TIKTOK,
        source_key="tiktok:source-123",
        destination_platform=Platform.YOUTUBE_SHORTS,
        render_id="render-one",
        content_sha256="e" * 64,
        allow_reconciliation_retry=True,
    )
    assert reopened["claimed"] is True

    with pytest.raises(ValueError):
        ledger.recover_stale_claims(now=datetime(2000, 1, 1))


def _tiktok_settings(tmp_path, **overrides) -> Settings:
    return Settings(
        mock_mode=True,
        publish_ledger_path=tmp_path / "publish-ledger.sqlite",
        _env_file=None,
        **overrides,
    )


def _refused_direct_post(ledger: PublishLedger, *, error: str) -> None:
    """Leave the ledger holding one TikTok source refused before it uploaded."""

    claimed = ledger.claim(
        thread_id="old",
        source_platform=Platform.YOUTUBE_SHORTS,
        source_key="youtube_shorts:zverev",
        destination_platform=Platform.TIKTOK,
        render_id="render-old",
        content_sha256="a" * 64,
    )
    assert claimed["claimed"] is True
    ledger.mark_needs_reconciliation(
        thread_id="old",
        platform=Platform.TIKTOK,
        render_id="render-old",
        error_message=error,
    )


def _reclaim_same_source(ledger: PublishLedger) -> dict:
    """Claim a fresh render of the source the refused attempt never spent."""

    return ledger.claim(
        thread_id="new",
        source_platform=Platform.YOUTUBE_SHORTS,
        source_key="youtube_shorts:zverev",
        destination_platform=Platform.TIKTOK,
        render_id="render-new",
        content_sha256="b" * 64,
    )


def test_draft_route_reclaims_a_source_direct_post_refused_unaudited(tmp_path) -> None:
    """The audit refusal is Direct Post's answer, so it must not hold the inbox.

    A 403 naming the unaudited client is proof TikTok created nothing, and the
    inbox endpoint is not gated behind that audit. Leaving the row to block the
    source key spends a render and a human approval on a publish that is then
    refused at the last step - the waste preflight already refuses to cause.
    """

    ledger = PublishLedger(
        settings=_tiktok_settings(tmp_path, tiktok_draft_route_enabled=True)
    )
    _refused_direct_post(
        ledger,
        error=(
            "HTTPStatusError HTTP 403 Forbidden "
            "(unaudited_client_can_only_post_to_private_accounts)"
        ),
    )

    reclaimed = _reclaim_same_source(ledger)

    assert reclaimed["claimed"] is True
    assert reclaimed["thread_id"] == "new"
    assert reclaimed["render_id"] == "render-new"
    assert reclaimed["status"] == "in_progress"


def test_audit_refusal_still_blocks_while_direct_post_is_the_only_route(
    tmp_path,
) -> None:
    """With no inbox route the refusal still describes the only path available."""

    ledger = PublishLedger(
        settings=_tiktok_settings(tmp_path, tiktok_draft_route_enabled=False)
    )
    _refused_direct_post(
        ledger,
        error=(
            "HTTPStatusError HTTP 403 Forbidden "
            "(unaudited_client_can_only_post_to_private_accounts)"
        ),
    )

    assert _reclaim_same_source(ledger)["claimed"] is False


def test_draft_route_does_not_reclaim_an_unexplained_reconciliation(tmp_path) -> None:
    """Only the audit refusal proves nothing was created; other errors do not."""

    ledger = PublishLedger(
        settings=_tiktok_settings(tmp_path, tiktok_draft_route_enabled=True)
    )
    _refused_direct_post(ledger, error="HTTPStatusError")

    assert _reclaim_same_source(ledger)["claimed"] is False


def _unavailable(ledger: PublishLedger) -> set[str]:
    return ledger.unavailable_source_keys(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
    )


def test_an_unreconciled_upload_keeps_its_source_out_of_discovery(tmp_path) -> None:
    """claim() refuses this source, so discovery must not render it again.

    successful_source_keys stays narrow: retry_publish.py reads it to prove the
    source is unspent before retrying exactly this needs_reconciliation row.
    """

    ledger = PublishLedger(settings=_tiktok_settings(tmp_path))
    _refused_direct_post(ledger, error="ConnectTimeout")

    assert _unavailable(ledger) == {"youtube_shorts:zverev"}
    assert (
        ledger.successful_source_keys(
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
        )
        == set()
    )
    assert _reclaim_same_source(ledger)["claimed"] is False


def test_a_publish_in_flight_keeps_its_source_out_of_discovery(tmp_path) -> None:
    """A live claim refuses a second claim, so a concurrent cycle must skip it."""

    ledger = PublishLedger(settings=_tiktok_settings(tmp_path))
    claimed = ledger.claim(
        thread_id="old",
        source_platform=Platform.YOUTUBE_SHORTS,
        source_key="youtube_shorts:zverev",
        destination_platform=Platform.TIKTOK,
        render_id="render-old",
        content_sha256="a" * 64,
    )
    assert claimed["status"] == "in_progress"

    assert _unavailable(ledger) == {"youtube_shorts:zverev"}
    assert _reclaim_same_source(ledger)["claimed"] is False


def test_a_supersedable_audit_refusal_stays_available_to_discovery(tmp_path) -> None:
    """Discovery and claim() agree on which audit refusals release the source."""

    refusal = (
        "HTTPStatusError HTTP 403 Forbidden "
        "(unaudited_client_can_only_post_to_private_accounts)"
    )
    open_route = PublishLedger(
        settings=_tiktok_settings(
            tmp_path / "open", tiktok_draft_route_enabled=True
        )
    )
    _refused_direct_post(open_route, error=refusal)
    closed_route = PublishLedger(
        settings=_tiktok_settings(
            tmp_path / "closed", tiktok_draft_route_enabled=False
        )
    )
    _refused_direct_post(closed_route, error=refusal)

    assert _unavailable(open_route) == set()
    assert _unavailable(closed_route) == {"youtube_shorts:zverev"}


def test_operator_release_frees_a_source_no_provider_ever_spent(tmp_path) -> None:
    """The operator can retire a reservation after confirming nothing was created.

    retry_publish.py covers the other answer - the attempt is uncertain, so
    publish it - but until now there was no way to record "I checked the account
    and nothing is there". The row sat on the source key forever, and the only
    way past it was to publish a clip the operator did not want.
    """

    ledger = PublishLedger(settings=_settings(tmp_path))
    assert _claim(ledger, thread_id="one", digest="e" * 64)["claimed"] is True
    ledger.mark_needs_reconciliation(
        thread_id="one",
        platform=Platform.YOUTUBE_SHORTS,
        render_id="render-one",
        error_message="HTTPStatusError",
    )
    assert _claim(ledger, thread_id="two", digest="f" * 64)["claimed"] is False

    ledger.release_unspent_source(
        thread_id="one",
        platform=Platform.YOUTUBE_SHORTS,
        render_id="render-one",
        confirmed_not_published=True,
    )

    assert _claim(ledger, thread_id="two", digest="f" * 64)["claimed"] is True


def test_operator_release_refuses_without_explicit_confirmation(tmp_path) -> None:
    ledger = PublishLedger(settings=_settings(tmp_path))
    _claim(ledger, thread_id="one", digest="e" * 64)
    ledger.mark_needs_reconciliation(
        thread_id="one",
        platform=Platform.YOUTUBE_SHORTS,
        render_id="render-one",
        error_message="HTTPStatusError",
    )

    with pytest.raises(ValueError, match="confirmed_not_published"):
        ledger.release_unspent_source(
            thread_id="one",
            platform=Platform.YOUTUBE_SHORTS,
            render_id="render-one",
            confirmed_not_published=False,
        )

    assert _claim(ledger, thread_id="two", digest="f" * 64)["claimed"] is False


@pytest.mark.parametrize("status", ["success", "drafted", "in_progress"])
def test_operator_release_never_drops_a_live_or_real_publication(
    tmp_path, status: str
) -> None:
    """Only an uncertain attempt is releasable; anything real stays on the gate."""

    ledger = PublishLedger(settings=_settings(tmp_path))
    assert _claim(ledger, thread_id="one", digest="e" * 64)["claimed"] is True
    if status == "success":
        ledger.mark_success(
            thread_id="one",
            platform=Platform.YOUTUBE_SHORTS,
            render_id="render-one",
            url="https://youtube.com/shorts/real",
        )
    elif status == "drafted":
        ledger.mark_drafted(
            thread_id="one",
            platform=Platform.YOUTUBE_SHORTS,
            render_id="render-one",
            publish_id="publish-1",
        )

    with pytest.raises(RuntimeError, match="needs_reconciliation"):
        ledger.release_unspent_source(
            thread_id="one",
            platform=Platform.YOUTUBE_SHORTS,
            render_id="render-one",
            confirmed_not_published=True,
        )

    assert _claim(ledger, thread_id="two", digest="f" * 64)["claimed"] is False


def test_reconciliation_retry_requires_the_approved_publish_options(tmp_path) -> None:
    ledger = PublishLedger(settings=_settings(tmp_path))

    def _retry_claim(approval_digest: str | None) -> dict:
        return ledger.claim(
            thread_id="one",
            source_platform=Platform.TIKTOK,
            source_key="tiktok:source-123",
            destination_platform=Platform.YOUTUBE_SHORTS,
            render_id="render-one",
            content_sha256="e" * 64,
            approval_sha256=approval_digest,
            allow_reconciliation_retry=True,
        )

    claimed = ledger.claim(
        thread_id="one",
        source_platform=Platform.TIKTOK,
        source_key="tiktok:source-123",
        destination_platform=Platform.YOUTUBE_SHORTS,
        render_id="render-one",
        content_sha256="e" * 64,
        approval_sha256="1" * 64,
    )
    assert claimed["claimed"] is True
    ledger.mark_needs_reconciliation(
        thread_id="one",
        platform=Platform.YOUTUBE_SHORTS,
        render_id="render-one",
        error_message="WriteTimeout",
    )

    # Publish options that changed after the review cannot reopen the claim.
    assert _retry_claim("2" * 64)["claimed"] is False
    assert _retry_claim("1" * 64)["claimed"] is True

    with pytest.raises(ValueError, match="approval digest"):
        _retry_claim("1" * 32)


def test_existing_ledger_gains_the_approval_digest_column(tmp_path) -> None:
    settings = _settings(tmp_path)
    ledger = PublishLedger(settings=settings)
    _claim(ledger, thread_id="one", digest="e" * 64)
    with sqlite3.connect(ledger.path) as connection:
        connection.execute("ALTER TABLE publish_attempts DROP COLUMN approval_sha256")

    migrated = PublishLedger(settings=settings)
    record = migrated.record_for("one", Platform.YOUTUBE_SHORTS, "render-one")

    assert record["approval_sha256"] is None


def test_publish_ledger_does_not_chmod_shared_parent(tmp_path) -> None:
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o755)
    shared.chmod(0o755)
    ledger = PublishLedger(settings=_settings(shared))

    assert stat.S_IMODE(shared.stat().st_mode) == 0o755
    assert ledger.path.parent != shared
    assert stat.S_IMODE(ledger.path.parent.stat().st_mode) == 0o700


def test_legacy_publish_ledger_is_copied_without_removal(tmp_path) -> None:
    settings = _settings(tmp_path)
    original = PublishLedger(settings=settings)
    _claim(original, thread_id="legacy", digest="d" * 64)
    legacy_path = original.requested_path
    with sqlite3.connect(original.path) as source:
        with sqlite3.connect(legacy_path) as destination:
            source.backup(destination)
    shutil.rmtree(original.path.parent)

    migrated = PublishLedger(settings=settings)

    assert legacy_path.exists()
    assert migrated.record_for(
        "legacy",
        Platform.YOUTUBE_SHORTS,
        "render-legacy",
    ) is not None


def test_publish_ledger_rejects_symlinked_legacy_path(tmp_path) -> None:
    settings = _settings(tmp_path)
    effective_path = settings.publish_ledger_path.with_name("publish-ledger.mock.sqlite")
    effective_path.symlink_to(tmp_path / "target.sqlite")

    with pytest.raises(ValueError, match="symlink"):
        PublishLedger(settings=settings)


def _claim_tiktok(ledger: PublishLedger, *, thread_id: str, digest: str) -> dict:
    return ledger.claim(
        thread_id=thread_id,
        source_platform=Platform.YOUTUBE_SHORTS,
        source_key="youtube_shorts:source-abc",
        destination_platform=Platform.TIKTOK,
        render_id=f"render-{thread_id}",
        content_sha256=digest,
    )


def test_a_draft_does_not_clear_an_earlier_audit_refusal(tmp_path) -> None:
    """A draft says nothing about whether Direct Post works.

    last_terminal_error is what the preflight audit guard reads, and it returns
    None as soon as the newest row is not a failure. If a draft counted as one
    of those, uploading a draft would silently reopen the route that TikTok
    refuses, and the next cycle would spend a full render re-earning the 403.
    """

    ledger = PublishLedger(settings=_settings(tmp_path))
    _claim_tiktok(ledger, thread_id="refused", digest="c" * 64)
    ledger.mark_needs_reconciliation(
        thread_id="refused",
        platform=Platform.TIKTOK,
        render_id="render-refused",
        error_message=(
            "HTTPStatusError HTTP 403 Forbidden "
            "(unaudited_client_can_only_post_to_private_accounts)"
        ),
    )
    assert "unaudited_client" in (
        ledger.last_terminal_error(destination_platform=Platform.TIKTOK) or ""
    )

    ledger.claim(
        thread_id="drafted",
        source_platform=Platform.YOUTUBE_SHORTS,
        source_key="youtube_shorts:source-def",
        destination_platform=Platform.TIKTOK,
        render_id="render-drafted",
        content_sha256="d" * 64,
    )
    ledger.mark_drafted(
        thread_id="drafted",
        platform=Platform.TIKTOK,
        render_id="render-drafted",
        publish_id="v_inbox_file~v2.123",
    )

    assert "unaudited_client" in (
        ledger.last_terminal_error(destination_platform=Platform.TIKTOK) or ""
    )


def test_a_draft_is_not_a_published_post(tmp_path) -> None:
    ledger = PublishLedger(settings=_settings(tmp_path))
    _claim_tiktok(ledger, thread_id="one", digest="e" * 64)
    ledger.mark_drafted(
        thread_id="one",
        platform=Platform.TIKTOK,
        render_id="render-one",
        publish_id="v_inbox_file~v2.456",
    )

    assert ledger.has_successful_post(destination_platform=Platform.TIKTOK) is False
    assert (
        ledger.successful_publish_count(
            destination_platform=Platform.TIKTOK,
            since=datetime.now(timezone.utc) - timedelta(days=1),
        )
        == 0
    )
    assert ledger.successful_publications(destination_platform=Platform.TIKTOK) == []


def test_a_draft_still_consumes_its_source(tmp_path) -> None:
    """Otherwise every cycle re-renders the same clip into another duplicate draft."""

    ledger = PublishLedger(settings=_settings(tmp_path))
    _claim_tiktok(ledger, thread_id="one", digest="f" * 64)
    ledger.mark_drafted(
        thread_id="one",
        platform=Platform.TIKTOK,
        render_id="render-one",
        publish_id="v_inbox_file~v2.789",
    )

    assert ledger.successful_source_keys(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
    ) == {"youtube_shorts:source-abc"}


def test_inbox_handoff_can_be_reconciled_to_a_completed_post(tmp_path) -> None:
    ledger = PublishLedger(settings=_settings(tmp_path))
    _claim_tiktok(ledger, thread_id="one", digest="a" * 64)
    ledger.mark_drafted(
        thread_id="one",
        platform=Platform.TIKTOK,
        render_id="render-one",
        publish_id="v_inbox_file~v2.complete",
    )

    drafts = ledger.drafted_publications()
    assert [record["publication_id"] for record in drafts] == [
        "v_inbox_file~v2.complete"
    ]

    changed = ledger.record_draft_handoff_status(
        thread_id="one",
        render_id="render-one",
        publish_id="v_inbox_file~v2.complete",
        handoff_status="PUBLISH_COMPLETE",
        post_id="public-post-1",
        share_url="https://www.tiktok.com/@creator/video/public-post-1",
    )

    record = ledger.record_for("one", Platform.TIKTOK, "render-one")
    assert changed is True
    assert record is not None
    assert record["status"] == "success"
    assert record["handoff_status"] == "PUBLISH_COMPLETE"
    assert record["handoff_post_id"] == "public-post-1"
    assert ledger.drafted_publications() == []


def test_opening_a_legacy_draft_backfills_its_inbox_handoff_status(tmp_path) -> None:
    settings = _settings(tmp_path)
    ledger = PublishLedger(settings=settings)
    _claim_tiktok(ledger, thread_id="one", digest="a" * 64)
    ledger.mark_drafted(
        thread_id="one",
        platform=Platform.TIKTOK,
        render_id="render-one",
        publish_id="v_inbox_file~v2.legacy",
    )
    with sqlite3.connect(ledger.path) as connection:
        connection.execute(
            """
            UPDATE publish_attempts
            SET handoff_status = NULL, handoff_checked_at = NULL
            WHERE thread_id = 'one'
            """
        )

    reopened = PublishLedger(settings=settings)
    record = reopened.record_for("one", Platform.TIKTOK, "render-one")

    assert reopened.tiktok_handoff_summary() == {"SEND_TO_USER_INBOX": 1}
    assert record is not None
    assert record["handoff_checked_at"] == record["updated_at"]


def test_failed_inbox_handoff_requires_reconciliation(tmp_path) -> None:
    ledger = PublishLedger(settings=_settings(tmp_path))
    _claim_tiktok(ledger, thread_id="one", digest="b" * 64)
    ledger.mark_drafted(
        thread_id="one",
        platform=Platform.TIKTOK,
        render_id="render-one",
        publish_id="v_inbox_file~v2.failed",
    )

    ledger.record_draft_handoff_status(
        thread_id="one",
        render_id="render-one",
        publish_id="v_inbox_file~v2.failed",
        handoff_status="FAILED",
        failure_reason="video_pull_failed",
    )

    record = ledger.record_for("one", Platform.TIKTOK, "render-one")
    assert record is not None
    assert record["status"] == "needs_reconciliation"
    assert record["handoff_status"] == "FAILED"
    assert "video_pull_failed" in record["error_message"]


def test_expired_inbox_handoff_can_be_corrected_by_the_operator(tmp_path) -> None:
    ledger = PublishLedger(settings=_settings(tmp_path))
    _claim_tiktok(ledger, thread_id="one", digest="b" * 64)
    ledger.mark_drafted(
        thread_id="one",
        platform=Platform.TIKTOK,
        render_id="render-one",
        publish_id="v_inbox_file~v2.expired",
    )

    assert ledger.record_draft_handoff_status(
        thread_id="one",
        render_id="render-one",
        publish_id="v_inbox_file~v2.expired",
        handoff_status="EXPIRED",
        failure_reason="operator action window elapsed",
    )
    assert ledger.record_operator_draft_outcome(
        thread_id="one",
        render_id="render-one",
        published=True,
    )

    record = ledger.record_for("one", Platform.TIKTOK, "render-one")
    assert record is not None
    assert record["status"] == "success"
    assert record["handoff_status"] == "PUBLISH_COMPLETE"


def test_an_existing_ledger_migrates_to_accept_drafts(tmp_path) -> None:
    """The live ledger predates the draft state and its CHECK forbids it.

    SQLite cannot alter a CHECK constraint in place, so opening an older
    database has to rebuild the table rather than fail on the first draft.
    """

    settings = _settings(tmp_path)
    path = settings.publish_ledger_path.with_name("publish-ledger.mock.sqlite")
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        connection.execute(
            """
            CREATE TABLE publish_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                thread_id TEXT NOT NULL,
                source_platform TEXT NOT NULL,
                source_key TEXT NOT NULL,
                destination_platform TEXT NOT NULL,
                render_id TEXT NOT NULL,
                content_sha256 TEXT NOT NULL,
                status TEXT NOT NULL CHECK (
                    status IN ('in_progress', 'success', 'needs_reconciliation')
                ),
                url TEXT,
                error_message TEXT,
                updated_at TEXT NOT NULL,
                UNIQUE (source_platform, source_key, destination_platform),
                UNIQUE (destination_platform, content_sha256)
            )
            """
        )
        connection.execute(
            """
            INSERT INTO publish_attempts (
                thread_id, source_platform, source_key, destination_platform,
                render_id, content_sha256, status, url, error_message, updated_at
            ) VALUES (
                'old', 'youtube_shorts', 'youtube_shorts:kept', 'tiktok',
                'render-old', ?, 'success', 'https://tiktok.com/kept', NULL,
                '2026-07-24T16:27:29+00:00'
            )
            """,
            ("0" * 64,),
        )

    ledger = PublishLedger(settings=settings)
    _claim_tiktok(ledger, thread_id="new", digest="1" * 64)
    ledger.mark_drafted(
        thread_id="new",
        platform=Platform.TIKTOK,
        render_id="render-new",
        publish_id="v_inbox_file~v2.migrated",
    )

    assert ledger.successful_source_keys(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
    ) == {"youtube_shorts:kept", "youtube_shorts:source-abc"}


def test_the_draft_approval_says_it_is_not_a_post(monkeypatch, tmp_path) -> None:
    """Approving a draft must not read as approving a publication.

    On this route TikTok is sent no caption, privacy level or interaction
    settings, so presenting the usual post-options block would collect consent
    for choices that are actually made later, by hand, in the app.
    """

    import config
    import graph
    from models import Platform

    settings = Settings(
        mock_mode=True,
        tiktok_draft_route_enabled=True,
        publish_ledger_path=tmp_path / "publish-ledger.sqlite",
        _env_file=None,
    )
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    monkeypatch.setattr(graph, "get_settings", lambda: settings)

    from models import OptimizedMetadata

    metadata = OptimizedMetadata(
        platform=Platform.TIKTOK,
        title="Alcaraz",
        caption="Alcaraz turns defence into attack",
        hashtags=["#tennis"],
        attribution="Clip: @example_creator_a",
    )
    monkeypatch.setattr(graph, "_metadata_for_platform", lambda _state: metadata)
    state = type("S", (), {"destination_platform": Platform.TIKTOK})()
    summary = graph._destination_options_summary(state)

    # The upload lands as a notification in the Inbox tab, never under Drafts,
    # so the prompt has to send the creator to the tab that will actually have
    # it - and say plainly that Drafts will not.
    assert "inbox" in summary.lower()
    assert "notification" in summary
    assert "not appear under Drafts" in summary
    assert "does not post anything" in summary
    # One approval has to cover the caption too, because the creator pastes it
    # by hand and TikTok never receives what we generated.
    assert (
        "Alcaraz turns defence into attack\n\n#tennis\nClip: @example_creator_a" in summary
    )


def test_tiktok_handoff_sla_counts_pending_creator_actions(tmp_path) -> None:
    settings = _settings(tmp_path).model_copy(
        update={"tiktok_handoff_sla_seconds": 3600}
    )
    ledger = PublishLedger(settings=settings)
    _claim_tiktok(ledger, thread_id="waiting", digest="e" * 64)
    ledger.mark_drafted(
        thread_id="waiting",
        platform=Platform.TIKTOK,
        render_id="render-waiting",
        publish_id="v_inbox_file~v2.waiting",
    )

    summary = ledger.tiktok_handoff_sla_summary(
        now=datetime.now(timezone.utc) + timedelta(hours=2)
    )

    assert summary["waiting"] == 1
    assert summary["over_sla"] == 1
    assert summary["oldest_age_seconds"] >= 7190
    assert summary["sla_seconds"] == 3600
