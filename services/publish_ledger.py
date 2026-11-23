"""Transactional local publish ledger for deduplication and fail-safe retries."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from config import Settings, get_settings
from models import Platform
from services.checkpoint_security import (
    dedicated_storage_path,
    ensure_dedicated_storage_directory,
    migrate_legacy_sqlite,
    secure_private_file,
)

# TikTok's refusal when an unaudited client asks Direct Post for a non-private
# post. It names the client, not the clip, and it is returned before anything is
# created - which is what makes a row carrying it safe to supersede.
UNAUDITED_CLIENT_MARKER = "unaudited_client_can_only_post_to_private_accounts"


class PublishLedger:
    """Atomically claim source/platform publications before external side effects."""

    def __init__(
        self,
        settings: Settings | None = None,
        runs_dir: Path | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        raw_path = (
            runs_dir / "publish_ledger.sqlite"
            if runs_dir is not None
            else self.settings.publish_ledger_path
        ).expanduser()
        # Keep mock canary attempts in a separate ledger so a mock success can
        # never poison the live source/content dedup gate (and vice versa).
        if self.settings.use_mock_publisher:
            raw_path = raw_path.with_name(f"{raw_path.stem}.mock{raw_path.suffix}")
        self.requested_path = raw_path
        self.path = dedicated_storage_path(raw_path, "ledgers")
        self._prepare_database()

    def record_for(
        self,
        thread_id: str,
        platform: Platform,
        render_id: str,
    ) -> dict[str, Any] | None:
        """Return a prior attempt for this thread/render/platform."""

        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT * FROM publish_attempts
                WHERE thread_id = ? AND destination_platform = ? AND render_id = ?
                """,
                (thread_id, platform.value, render_id),
            ).fetchone()
        return self._record(row)

    def _supersedes_audit_refusal(
        self,
        existing: sqlite3.Row,
        *,
        destination_platform: Platform,
    ) -> bool:
        """Say whether a blocking row is a spent audit refusal, not a live claim.

        TikTok answers Direct Post from an unaudited client with a 403 that names
        the client and creates nothing, so the source it reserved was never
        spent. Once the inbox route carries the post - or the audit clears - that
        row describes a path the pipeline no longer takes, and holding the source
        key on it only buys a render and a human approval for a publish that is
        refused at the last step.

        This mirrors the carve-out in services/preflight.py, which already lets
        these cycles start for the same reason. The two gates disagreeing is what
        let an approved render reach the publish node and die there.

        The test is deliberately narrow. Only the audit marker proves nothing was
        created; any other reconciliation reason stays blocked for the operator,
        because a row that might describe a real upload must never be reused.
        """

        if destination_platform is not Platform.TIKTOK:
            return False
        if existing["status"] != "needs_reconciliation":
            return False
        if UNAUDITED_CLIENT_MARKER not in (existing["error_message"] or ""):
            return False
        return (
            self.settings.tiktok_draft_route_enabled
            or self.settings.tiktok_client_audited
        )

    def successful_source_keys(
        self,
        *,
        source_platform: Platform,
        destination_platform: Platform,
    ) -> set[str]:
        """Return source keys already spent on the selected destination.

        Drafts count here even though they are not publications. This method
        answers "has this source already been used", not "has it been posted" -
        re-rendering a clip that is sitting in the creator's drafts produces a
        duplicate, which is the same waste a published post would be.
        """

        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT source_key FROM publish_attempts
                WHERE source_platform = ? AND destination_platform = ?
                  AND status IN ('success', 'drafted')
                """,
                (source_platform.value, destination_platform.value),
            ).fetchall()
        return {str(row["source_key"]) for row in rows}

    def unavailable_source_keys(
        self,
        *,
        source_platform: Platform,
        destination_platform: Platform,
    ) -> set[str]:
        """Return source keys discovery must not pick for the selected destination.

        This is successful_source_keys plus every unresolved upload. An
        in_progress or needs_reconciliation row holds its source key against
        claim() until the publish finishes or an operator settles it, so a source
        picked while one exists is rendered and approved only to be refused at
        the publish node - on 2026-10-06 one timed-out YouTube upload sent the
        same clip round that loop three times.

        The one exception is the TikTok audit refusal claim() itself supersedes:
        that row proves nothing was created, so its source stays pickable.

        Kept apart from successful_source_keys because retry_publish.py reads
        that set to prove a source is unspent, and the row it is retrying is
        itself needs_reconciliation.
        """

        keys = self.successful_source_keys(
            source_platform=source_platform,
            destination_platform=destination_platform,
        )
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT source_key, status, error_message FROM publish_attempts
                WHERE source_platform = ? AND destination_platform = ?
                  AND status IN ('in_progress', 'needs_reconciliation')
                """,
                (source_platform.value, destination_platform.value),
            ).fetchall()
        keys.update(
            str(row["source_key"])
            for row in rows
            if not self._supersedes_audit_refusal(
                row, destination_platform=destination_platform
            )
        )
        return keys

    def successful_publish_count(
        self,
        *,
        destination_platform: Platform,
        since: datetime,
    ) -> int:
        """Count successful posts to a destination at or after a UTC instant."""

        if since.tzinfo is None:
            raise ValueError("since must be timezone-aware")
        threshold = since.astimezone(timezone.utc).isoformat()
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT COUNT(*) AS total FROM publish_attempts
                WHERE destination_platform = ? AND status = 'success'
                  AND updated_at >= ?
                """,
                (destination_platform.value, threshold),
            ).fetchone()
        return int(row["total"]) if row is not None else 0

    def drafted_count(
        self,
        *,
        destination_platform: Platform,
        since: datetime,
        until: datetime | None = None,
    ) -> int:
        """Count drafts delivered within an optional half-open UTC window.

        Kept apart from successful_publish_count because a draft is finished
        work that nobody can see yet: only the creator can turn it into a post,
        so it belongs in a nudge rather than in any total of what went out.
        """

        if since.tzinfo is None or (until is not None and until.tzinfo is None):
            raise ValueError("draft count bounds must be timezone-aware")
        threshold = since.astimezone(timezone.utc).isoformat()
        upper = until.astimezone(timezone.utc).isoformat() if until else None
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT COUNT(*) AS total FROM publish_attempts
                WHERE destination_platform = ? AND status = 'drafted'
                  AND updated_at >= ?
                  AND (? IS NULL OR updated_at < ?)
                """,
                (
                    destination_platform.value,
                    threshold,
                    upper,
                    upper,
                ),
            ).fetchone()
        return int(row["total"]) if row is not None else 0

    def has_successful_post(self, *, destination_platform: Platform) -> bool:
        """Return whether any prior post to this destination already succeeded."""

        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT 1 FROM publish_attempts
                WHERE destination_platform = ? AND status = 'success'
                LIMIT 1
                """,
                (destination_platform.value,),
            ).fetchone()
        return row is not None

    def latest_successful_publish_at(
        self,
        *,
        destination_platform: Platform,
    ) -> datetime | None:
        """Return the latest confirmed publication time for one destination."""

        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT MAX(updated_at) AS published_at FROM publish_attempts
                WHERE destination_platform = ? AND status = 'success'
                """,
                (destination_platform.value,),
            ).fetchone()
        raw = row["published_at"] if row is not None else None
        if not raw:
            return None
        observed = datetime.fromisoformat(str(raw))
        if observed.tzinfo is None:
            observed = observed.replace(tzinfo=timezone.utc)
        return observed.astimezone(timezone.utc)

    def claim(
        self,
        *,
        thread_id: str,
        source_platform: Platform,
        source_key: str,
        destination_platform: Platform,
        render_id: str,
        content_sha256: str,
        allow_reconciliation_retry: bool = False,
        approval_sha256: str | None = None,
        origin_account: str | None = None,
        source_id: str | None = None,
        hook_text: str | None = None,
        metadata_title: str | None = None,
        duration_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Reserve one source/destination and content digest in a single transaction.

        A reconciliation retry is intentionally opt-in and only reopens the exact
        same thread/render/content claim after an operator has confirmed that the
        uncertain provider attempt did not publish.
        """

        if len(content_sha256) != 64:
            raise ValueError("publish claim requires a SHA-256 content digest")
        if approval_sha256 is not None and len(approval_sha256) != 64:
            raise ValueError("publish claim requires a SHA-256 approval digest")
        context = {
            "origin_account": self._bounded_optional_text(
                origin_account, "origin_account", 200
            ),
            "source_id": self._bounded_optional_text(source_id, "source_id", 300),
            "hook_text": self._bounded_optional_text(hook_text, "hook_text", 120),
            "metadata_title": self._bounded_optional_text(
                metadata_title, "metadata_title", 100
            ),
        }
        if duration_seconds is not None and not 0 < duration_seconds <= 600:
            raise ValueError("duration_seconds must be between 0 and 600")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                existing = connection.execute(
                    """
                    SELECT * FROM publish_attempts
                    WHERE (
                        source_platform = ? AND source_key = ? AND destination_platform = ?
                    ) OR (
                        destination_platform = ? AND content_sha256 = ?
                    )
                    LIMIT 1
                    """,
                    (
                        source_platform.value,
                        source_key,
                        destination_platform.value,
                        destination_platform.value,
                        content_sha256,
                    ),
                ).fetchone()
                if existing is not None:
                    # A reopen keeps the options the human reviewed: an approval
                    # digest recorded at claim time must still match the one the
                    # retry computes, otherwise the render needs a fresh review.
                    same_attempt = (
                        existing["thread_id"] == thread_id
                        and existing["render_id"] == render_id
                        and existing["content_sha256"] == content_sha256
                        and (
                            approval_sha256 is None
                            or existing["approval_sha256"] is None
                            or existing["approval_sha256"] == approval_sha256
                        )
                    )
                    if (
                        allow_reconciliation_retry
                        and same_attempt
                        and existing["status"] == "needs_reconciliation"
                    ):
                        now = self._now()
                        connection.execute(
                            """
                            UPDATE publish_attempts
                            SET status = 'in_progress', url = NULL,
                                error_message = ?, updated_at = ?
                            WHERE id = ?
                            """,
                            (
                                "operator confirmed provider did not publish; retry reopened",
                                now,
                                existing["id"],
                            ),
                        )
                        connection.commit()
                        return {
                            **dict(existing),
                            "status": "in_progress",
                            "url": None,
                            "error_message": (
                                "operator confirmed provider did not publish; "
                                "retry reopened"
                            ),
                            "updated_at": now,
                            "claimed": True,
                        }
                    if self._supersedes_audit_refusal(
                        existing, destination_platform=destination_platform
                    ):
                        now = self._now()
                        connection.execute(
                            """
                            UPDATE publish_attempts
                            SET thread_id = ?, render_id = ?, content_sha256 = ?,
                                approval_sha256 = ?, status = 'in_progress',
                                url = NULL, error_message = ?, publication_id = NULL,
                                origin_account = ?, source_id = ?, hook_text = ?,
                                metadata_title = ?, duration_seconds = ?,
                                updated_at = ?
                            WHERE id = ?
                            """,
                            (
                                thread_id,
                                render_id,
                                content_sha256,
                                approval_sha256,
                                (
                                    "superseded: TikTok refused the prior Direct Post "
                                    "attempt as an unaudited client, so nothing was "
                                    "created and the source is unspent"
                                ),
                                context["origin_account"],
                                context["source_id"],
                                context["hook_text"],
                                context["metadata_title"],
                                duration_seconds,
                                now,
                                existing["id"],
                            ),
                        )
                        connection.commit()
                        return {
                            "thread_id": thread_id,
                            "source_platform": source_platform.value,
                            "source_key": source_key,
                            "destination_platform": destination_platform.value,
                            "render_id": render_id,
                            "content_sha256": content_sha256,
                            "approval_sha256": approval_sha256,
                            "status": "in_progress",
                            "url": None,
                            "error_message": None,
                            "publication_id": None,
                            "updated_at": now,
                            "claimed": True,
                        }
                    connection.commit()
                    record = self._record(existing) or {}
                    record["claimed"] = False
                    return record

                now = self._now()
                connection.execute(
                    """
                    INSERT INTO publish_attempts (
                        thread_id, source_platform, source_key, destination_platform,
                        render_id, content_sha256, approval_sha256, status, url,
                        error_message, updated_at,
                        origin_account, source_id, hook_text, metadata_title,
                        duration_seconds
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'in_progress', NULL, NULL, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        thread_id,
                        source_platform.value,
                        source_key,
                        destination_platform.value,
                        render_id,
                        content_sha256,
                        approval_sha256,
                        now,
                        context["origin_account"],
                        context["source_id"],
                        context["hook_text"],
                        context["metadata_title"],
                        duration_seconds,
                    ),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise

        return {
            "thread_id": thread_id,
            "source_platform": source_platform.value,
            "source_key": source_key,
            "destination_platform": destination_platform.value,
            "render_id": render_id,
            "content_sha256": content_sha256,
            "approval_sha256": approval_sha256,
            "status": "in_progress",
            "url": None,
            "error_message": None,
            "updated_at": now,
            **context,
            "duration_seconds": duration_seconds,
            "claimed": True,
        }

    def mark_success(
        self,
        thread_id: str,
        platform: Platform,
        render_id: str,
        url: str,
        *,
        publication_id: str | None = None,
    ) -> None:
        """Mark a claimed attempt as successfully published."""

        normalized_publication_id = self._bounded_optional_text(
            publication_id, "publication_id", 300
        )
        self._mark(
            thread_id=thread_id,
            platform=platform,
            render_id=render_id,
            status="success",
            url=url,
            error_message=None,
            publication_id=normalized_publication_id,
        )

    def mark_needs_reconciliation(
        self,
        thread_id: str,
        platform: Platform,
        render_id: str,
        error_message: str,
    ) -> None:
        """Block blind retries after an uncertain external side effect."""

        self._mark(
            thread_id=thread_id,
            platform=platform,
            render_id=render_id,
            status="needs_reconciliation",
            url=None,
            error_message=error_message[:200],
            publication_id=None,
        )

    def mark_drafted(
        self,
        thread_id: str,
        platform: Platform,
        render_id: str,
        publish_id: str,
    ) -> None:
        """Record an upload that reached the creator's drafts, not the feed.

        A draft is initially invisible to every count that means "published".
        The creator finishes it in the app; the handoff worker then follows this
        publish id to PUBLISH_COMPLETE or FAILED. It still consumes the source
        key while waiting, because the alternative is rendering the same clip
        into a fresh duplicate Inbox upload on every later cycle.
        """

        self._mark(
            thread_id=thread_id,
            platform=platform,
            render_id=render_id,
            status="drafted",
            url=None,
            error_message=None,
            publication_id=self._bounded_optional_text(
                publish_id, "publish_id", 300
            ),
        )
        with self._connection() as connection:
            connection.execute(
                """
                UPDATE publish_attempts
                SET handoff_status = 'SEND_TO_USER_INBOX', handoff_checked_at = ?
                WHERE thread_id = ? AND destination_platform = ? AND render_id = ?
                """,
                (self._now(), thread_id, platform.value, render_id),
            )

    def drafted_publications(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """Return bounded Inbox uploads whose final TikTok outcome is unknown."""

        if not 1 <= limit <= 1_000:
            raise ValueError("draft publication limit must be between 1 and 1000")
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM publish_attempts
                WHERE destination_platform = ? AND status = 'drafted'
                  AND publication_id IS NOT NULL
                ORDER BY updated_at ASC
                LIMIT ?
                """,
                (Platform.TIKTOK.value, limit),
            ).fetchall()
        return [self._record(row) or {} for row in rows]

    def drafted_publications_by_render_reference(
        self,
        reference: str,
        *,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        """Resolve an operator-visible render suffix among pending handoffs."""

        normalized = reference.strip().casefold()
        if not normalized:
            return []
        with self._connection() as connection:
            exact = connection.execute(
                """
                SELECT * FROM publish_attempts
                WHERE destination_platform = ? AND status = 'drafted'
                  AND lower(render_id) = ?
                """,
                (Platform.TIKTOK.value, normalized),
            ).fetchall()
            rows = exact or connection.execute(
                """
                SELECT * FROM publish_attempts
                WHERE destination_platform = ? AND status = 'drafted'
                  AND instr(lower(render_id), ?) > 0
                ORDER BY updated_at ASC LIMIT ?
                """,
                (Platform.TIKTOK.value, normalized, max(1, min(limit, 20))),
            ).fetchall()
        return [self._record(row) or {} for row in rows]

    def record_operator_draft_outcome(
        self,
        *,
        thread_id: str,
        render_id: str,
        published: bool,
    ) -> bool:
        """Record the creator's explicit final result for an Inbox handoff."""

        record = self.record_for(thread_id, Platform.TIKTOK, render_id)
        if record is None:
            return False
        corrects_expiry = (
            record.get("status") == "needs_reconciliation"
            and record.get("handoff_status") == "EXPIRED"
        )
        if record.get("status") != "drafted" and not corrects_expiry:
            return False
        publish_id = str(record.get("publication_id") or "")
        if not publish_id:
            return False
        return self.record_draft_handoff_status(
            thread_id=thread_id,
            render_id=render_id,
            publish_id=publish_id,
            handoff_status="PUBLISH_COMPLETE" if published else "FAILED",
            failure_reason=None if published else "operator confirmed not published",
        )

    def record_draft_handoff_status(
        self,
        *,
        thread_id: str,
        render_id: str,
        publish_id: str,
        handoff_status: str,
        post_id: str | None = None,
        share_url: str | None = None,
        failure_reason: str | None = None,
    ) -> bool:
        """Persist the provider outcome after an Inbox upload was delivered."""

        normalized_status = handoff_status.strip().upper()
        if normalized_status not in {
            "SEND_TO_USER_INBOX",
            "PUBLISH_COMPLETE",
            "FAILED",
            "EXPIRED",
        }:
            raise ValueError("unsupported TikTok Inbox handoff status")
        normalized_post_id = self._bounded_optional_text(post_id, "post_id", 300)
        normalized_reason = self._bounded_optional_text(
            failure_reason, "failure_reason", 200
        )
        now = self._now()
        if normalized_status == "PUBLISH_COMPLETE":
            status = "success"
            error_message = None
        elif normalized_status == "FAILED":
            status = "needs_reconciliation"
            error_message = (
                f"TikTok Inbox handoff failed: {normalized_reason or 'unknown'}"
            )
        elif normalized_status == "EXPIRED":
            status = "needs_reconciliation"
            error_message = (
                "TikTok Inbox handoff expired without a confirmed publication outcome: "
                f"{normalized_reason or 'operator action window elapsed'}"
            )
        else:
            status = "drafted"
            error_message = None
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                UPDATE publish_attempts
                SET status = ?, url = ?, error_message = ?,
                    handoff_status = ?, handoff_checked_at = ?, handoff_post_id = ?,
                    updated_at = CASE WHEN ? = 'SEND_TO_USER_INBOX'
                        THEN updated_at ELSE ? END
                WHERE thread_id = ? AND destination_platform = ? AND render_id = ?
                  AND publication_id = ?
                  AND (
                    status = 'drafted'
                    OR (
                        status = 'needs_reconciliation'
                        AND handoff_status = 'EXPIRED'
                        AND ? IN ('PUBLISH_COMPLETE', 'FAILED')
                    )
                  )
                """,
                (
                    status,
                    share_url,
                    error_message,
                    normalized_status,
                    now,
                    normalized_post_id,
                    normalized_status,
                    now,
                    thread_id,
                    Platform.TIKTOK.value,
                    render_id,
                    publish_id,
                    normalized_status,
                ),
            )
            connection.commit()
        return cursor.rowcount == 1

    def tiktok_handoff_summary(self) -> dict[str, int]:
        """Return secret-free counts for the operations surface."""

        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT COALESCE(handoff_status, 'UNKNOWN') AS handoff_status,
                       COUNT(*) AS total
                FROM publish_attempts
                WHERE destination_platform = ? AND publication_id IS NOT NULL
                GROUP BY COALESCE(handoff_status, 'UNKNOWN')
                """,
                (Platform.TIKTOK.value,),
            ).fetchall()
        return {str(row["handoff_status"]): int(row["total"]) for row in rows}

    def mark_handoff_reminded(
        self,
        *,
        thread_id: str,
        render_id: str,
        reminded_at: datetime | None = None,
    ) -> bool:
        """Persist a successful operator nudge so cycles cannot spam Telegram."""

        instant = reminded_at or datetime.now(timezone.utc)
        if instant.tzinfo is None:
            raise ValueError("handoff reminder timestamp must be timezone-aware")
        with self._connection() as connection:
            cursor = connection.execute(
                """
                UPDATE publish_attempts SET handoff_reminded_at = ?
                WHERE thread_id = ? AND destination_platform = ? AND render_id = ?
                  AND status = 'drafted'
                """,
                (
                    instant.astimezone(timezone.utc).isoformat(),
                    thread_id,
                    Platform.TIKTOK.value,
                    render_id,
                ),
            )
        return cursor.rowcount == 1

    def tiktok_handoff_sla_summary(
        self,
        *,
        now: datetime | None = None,
    ) -> dict[str, int | float | None]:
        """Report waiting age separately from provider completion status."""

        instant = now or datetime.now(timezone.utc)
        if instant.tzinfo is None:
            raise ValueError("handoff SLA summary requires a timezone-aware instant")
        records = self.drafted_publications(limit=1_000)
        ages = [
            max(
                0.0,
                (
                    instant.astimezone(timezone.utc)
                    - datetime.fromisoformat(str(record["updated_at"])).astimezone(
                        timezone.utc
                    )
                ).total_seconds(),
            )
            for record in records
        ]
        return {
            "waiting": len(records),
            "over_sla": sum(
                age >= self.settings.tiktok_handoff_sla_seconds for age in ages
            ),
            "oldest_age_seconds": max(ages) if ages else None,
            "sla_seconds": self.settings.tiktok_handoff_sla_seconds,
        }

    def recover_stale_claims(self, *, now: datetime | None = None) -> int:
        """Age abandoned in-progress claims into operator reconciliation.

        A worker killed between the claim and its outcome leaves an `in_progress`
        row that no other code path can clear, which blocks the source key and the
        content digest forever. Ageing it keeps the gate closed - publication still
        requires the operator's explicit `retry_publish.py --confirm-not-published`
        - while making that documented recovery reachable.
        """

        instant = now or datetime.now(timezone.utc)
        if instant.tzinfo is None:
            raise ValueError("stale claim recovery requires a timezone-aware instant")
        threshold = (
            instant.astimezone(timezone.utc)
            - timedelta(seconds=self.settings.publish_claim_stale_seconds)
        ).isoformat()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                UPDATE publish_attempts
                SET status = 'needs_reconciliation', error_message = ?, updated_at = ?
                WHERE status = 'in_progress' AND updated_at <= ?
                """,
                (
                    "publish worker exited before recording an outcome; "
                    "confirm the destination account",
                    self._now(),
                    threshold,
                ),
            )
            recovered = cursor.rowcount
            connection.commit()
        return recovered

    def release_unspent_source(
        self,
        *,
        thread_id: str,
        platform: Platform,
        render_id: str,
        confirmed_not_published: bool = False,
    ) -> None:
        """Retire a reservation the operator has confirmed nothing ever spent.

        retry_publish.py answers the other half of an uncertain attempt - the
        asset may exist, so publish it and record the outcome. Nothing answered
        "I checked the destination account and it is not there", so the row sat
        on the source key permanently and the only way past it was to publish a
        clip the operator did not want.

        Deleting is deliberate. The ledger is the dedup gate, and it answers one
        question: has this source been spent on this destination? Once the
        operator confirms nothing was created, the honest answer is no. The
        attempt itself stays in the run audit log, which is the historical
        record.

        Only an uncertain attempt is releasable. A success, a draft, or a live
        in-progress claim describes something real, and dropping one of those
        would let the pipeline post a duplicate.
        """

        if not confirmed_not_published:
            raise ValueError(
                "release_unspent_source requires confirmed_not_published=True; "
                "check the destination account before retiring the claim"
            )
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                DELETE FROM publish_attempts
                WHERE thread_id = ? AND destination_platform = ? AND render_id = ?
                  AND status = 'needs_reconciliation'
                """,
                (thread_id, platform.value, render_id),
            )
            if cursor.rowcount != 1:
                connection.rollback()
                raise RuntimeError(
                    "no needs_reconciliation publish attempt matches this render"
                )
            connection.commit()

    def _mark(
        self,
        *,
        thread_id: str,
        platform: Platform,
        render_id: str,
        status: str,
        url: str | None,
        error_message: str | None,
        publication_id: str | None,
    ) -> None:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                UPDATE publish_attempts
                SET status = ?, url = ?, error_message = ?, publication_id = ?,
                    updated_at = ?
                WHERE thread_id = ? AND destination_platform = ? AND render_id = ?
                """,
                (
                    status,
                    url,
                    error_message,
                    publication_id,
                    self._now(),
                    thread_id,
                    platform.value,
                    render_id,
                ),
            )
            if cursor.rowcount != 1:
                connection.rollback()
                raise RuntimeError("publish attempt was not claimed by this thread")
            connection.commit()

    def _prepare_database(self) -> None:
        ensure_dedicated_storage_directory(self.requested_path.parent, "ledgers")
        migrate_legacy_sqlite(
            self.requested_path,
            self.path,
            category="ledgers",
        )
        secure_private_file(self.path, category="ledgers")
        with self._connection() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS publish_attempts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    thread_id TEXT NOT NULL,
                    source_platform TEXT NOT NULL,
                    source_key TEXT NOT NULL,
                    destination_platform TEXT NOT NULL,
                    render_id TEXT NOT NULL,
                    content_sha256 TEXT NOT NULL,
                    approval_sha256 TEXT,
                    status TEXT NOT NULL CHECK (
                        status IN (
                            'in_progress', 'success', 'needs_reconciliation', 'drafted'
                        )
                    ),
                    url TEXT,
                    error_message TEXT,
                    publication_id TEXT,
                    handoff_status TEXT,
                    handoff_checked_at TEXT,
                    handoff_post_id TEXT,
                    handoff_reminded_at TEXT,
                    origin_account TEXT,
                    source_id TEXT,
                    hook_text TEXT,
                    metadata_title TEXT,
                    duration_seconds REAL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (source_platform, source_key, destination_platform),
                    UNIQUE (destination_platform, content_sha256)
                )
                """
            )
            self._ensure_context_columns(connection)
            self._ensure_draft_status(connection)
            self._backfill_inbox_handoff_status(connection)
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS publish_attempt_thread_idx
                ON publish_attempts (thread_id, destination_platform, render_id)
                """
            )

    @staticmethod
    def _backfill_inbox_handoff_status(connection: sqlite3.Connection) -> None:
        """Make drafts created before handoff tracking visible as Inbox work."""

        connection.execute(
            """
            UPDATE publish_attempts
            SET handoff_status = 'SEND_TO_USER_INBOX',
                handoff_checked_at = COALESCE(handoff_checked_at, updated_at)
            WHERE destination_platform = ? AND status = 'drafted'
              AND publication_id IS NOT NULL AND handoff_status IS NULL
            """,
            (Platform.TIKTOK.value,),
        )

    @staticmethod
    def _ensure_draft_status(connection: sqlite3.Connection) -> None:
        """Widen an older CHECK constraint so it accepts the draft state.

        SQLite cannot alter a CHECK in place, so a ledger created before drafts
        existed has to be rebuilt. Every live row is copied first and the swap
        runs inside the caller's transaction, so a failure leaves the original
        table untouched rather than half-migrated.
        """

        definition = connection.execute(
            """
            SELECT sql FROM sqlite_master
            WHERE type = 'table' AND name = 'publish_attempts'
            """
        ).fetchone()
        if definition is None or "'drafted'" in str(definition["sql"]):
            return

        columns = [
            str(row["name"])
            for row in connection.execute("PRAGMA table_info(publish_attempts)")
        ]
        column_list = ", ".join(columns)
        connection.execute("ALTER TABLE publish_attempts RENAME TO publish_attempts_old")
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
                approval_sha256 TEXT,
                status TEXT NOT NULL CHECK (
                    status IN (
                        'in_progress', 'success', 'needs_reconciliation', 'drafted'
                    )
                ),
                url TEXT,
                error_message TEXT,
                publication_id TEXT,
                handoff_status TEXT,
                handoff_checked_at TEXT,
                handoff_post_id TEXT,
                handoff_reminded_at TEXT,
                origin_account TEXT,
                source_id TEXT,
                hook_text TEXT,
                metadata_title TEXT,
                duration_seconds REAL,
                updated_at TEXT NOT NULL,
                UNIQUE (source_platform, source_key, destination_platform),
                UNIQUE (destination_platform, content_sha256)
            )
            """
        )
        connection.execute(
            f"INSERT INTO publish_attempts ({column_list}) "  # noqa: S608 - names from PRAGMA
            f"SELECT {column_list} FROM publish_attempts_old"
        )
        connection.execute("DROP TABLE publish_attempts_old")

    def successful_publications(
        self,
        *,
        destination_platform: Platform,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """Return bounded successful records for owned-post follow-up services."""

        if not 1 <= limit <= 5_000:
            raise ValueError("successful publication limit must be between 1 and 5000")
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM publish_attempts
                WHERE destination_platform = ? AND status = 'success'
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (destination_platform.value, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def failure_reasons(
        self,
        *,
        destination_platform: Platform,
        since: datetime,
        until: datetime,
    ) -> tuple[tuple[str, int], ...]:
        """Group pipeline failure messages in a half-open window by exact text.

        Returned verbatim. Redaction belongs to whoever is about to display
        them, because this ledger is also read by callers that need the real
        provider message. Expired Inbox handoffs are excluded because they are
        operator follow-up and reported separately by expired_handoff_count.
        """

        if since.tzinfo is None or until.tzinfo is None:
            raise ValueError("failure reason counts require timezone-aware bounds")
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT error_message, COUNT(*) AS total FROM publish_attempts
                WHERE destination_platform = ?
                  AND status = 'needs_reconciliation'
                  AND COALESCE(handoff_status, '') != 'EXPIRED'
                  AND error_message IS NOT NULL AND error_message != ''
                  AND updated_at >= ? AND updated_at < ?
                GROUP BY error_message
                """,
                (
                    destination_platform.value,
                    since.astimezone(timezone.utc).isoformat(),
                    until.astimezone(timezone.utc).isoformat(),
                ),
            ).fetchall()
        return tuple(
            (str(row["error_message"]), int(row["total"])) for row in rows
        )

    def expired_handoff_count(
        self,
        *,
        since: datetime,
        until: datetime,
    ) -> int:
        """Count Inbox handoffs whose confirmation window expired this week."""

        if since.tzinfo is None or until.tzinfo is None:
            raise ValueError("handoff expiry bounds require timezone-aware values")
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT COUNT(*) AS total FROM publish_attempts
                WHERE destination_platform = ? AND handoff_status = 'EXPIRED'
                  AND updated_at >= ? AND updated_at < ?
                """,
                (
                    Platform.TIKTOK.value,
                    since.astimezone(timezone.utc).isoformat(),
                    until.astimezone(timezone.utc).isoformat(),
                ),
            ).fetchone()
        return int(row["total"]) if row is not None else 0

    def last_terminal_error(
        self,
        *,
        destination_platform: Platform,
    ) -> str | None:
        """Return the newest terminal failure reason for a destination, if any.

        Only a failure that outranks every later attempt is interesting, so a
        success after it clears the answer. Preflight uses this to avoid
        spending a whole cycle rediscovering a refusal the provider has already
        given.

        Drafts are excluded rather than treated as the newest word. A draft is
        neither a success at publishing nor a failure, so letting one become
        the newest row would clear a standing refusal it says nothing about -
        and the refusal this guards is TikTok's audit 403, which a draft
        upload does not test.
        """

        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT status, error_message FROM publish_attempts
                WHERE destination_platform = ? AND status != 'drafted'
                ORDER BY updated_at DESC, id DESC
                LIMIT 1
                """,
                (destination_platform.value,),
            ).fetchone()
        if row is None or row["status"] == "success":
            return None
        error_message = row["error_message"]
        return str(error_message) if error_message else None

    @staticmethod
    def _ensure_context_columns(connection: sqlite3.Connection) -> None:
        additions = {
            "approval_sha256": "TEXT",
            "publication_id": "TEXT",
            "origin_account": "TEXT",
            "source_id": "TEXT",
            "hook_text": "TEXT",
            "metadata_title": "TEXT",
            "duration_seconds": "REAL",
            "handoff_status": "TEXT",
            "handoff_checked_at": "TEXT",
            "handoff_post_id": "TEXT",
            "handoff_reminded_at": "TEXT",
        }
        if not PublishLedger._missing_columns(connection, additions):
            return
        # Re-check the columns inside a write transaction so the other route's
        # worker cannot add the same column between this read and the ALTER.
        connection.execute("BEGIN IMMEDIATE")
        try:
            for name, column_type in PublishLedger._missing_columns(
                connection, additions
            ).items():
                connection.execute(
                    f"ALTER TABLE publish_attempts ADD COLUMN {name} {column_type}"
                )
            connection.commit()
        except Exception:
            connection.rollback()
            raise

    @staticmethod
    def _missing_columns(
        connection: sqlite3.Connection,
        additions: dict[str, str],
    ) -> dict[str, str]:
        existing = {
            str(row["name"])
            for row in connection.execute("PRAGMA table_info(publish_attempts)")
        }
        return {
            name: column_type
            for name, column_type in additions.items()
            if name not in existing
        }

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        self._tighten_sidecar_permissions()
        connection = sqlite3.connect(
            self.path,
            timeout=30,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 30000")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = FULL")
        try:
            yield connection
        finally:
            connection.close()
            self._tighten_sidecar_permissions()

    def _tighten_sidecar_permissions(self) -> None:
        secure_private_file(self.path, category="ledgers")
        for suffix in ("-wal", "-shm"):
            secure_private_file(Path(f"{self.path}{suffix}"), category="ledgers")

    @staticmethod
    def _record(row: sqlite3.Row | None) -> dict[str, Any] | None:
        return dict(row) if row is not None else None

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _bounded_optional_text(
        value: str | None,
        label: str,
        max_length: int,
    ) -> str | None:
        if value is None:
            return None
        normalized = " ".join(value.split())
        if not normalized or len(normalized) > max_length:
            raise ValueError(f"{label} must contain 1-{max_length} characters")
        if any(ord(character) < 32 for character in normalized):
            raise ValueError(f"{label} must not contain control characters")
        return normalized
