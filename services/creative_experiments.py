"""Pre-registered creative variants with settled owned-post outcomes."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Literal

from config import Settings, get_settings
from models import Platform, StrictSchema
from pydantic import Field, model_validator
from services.checkpoint_security import (
    dedicated_storage_path,
    ensure_dedicated_storage_directory,
    migrate_legacy_sqlite,
    secure_private_file,
)


CreativeVariant = Literal["highlight", "analysis"]
ExperimentStatus = Literal["draft", "approved", "running", "stopped", "completed"]
MeasurementMode = Literal["youtube_derived", "manual_review"]


class ExperimentRegistration(StrictSchema):
    experiment_id: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")
    hypothesis: str = Field(min_length=10, max_length=1_000)
    primary_metric: str = Field(min_length=3, max_length=100)
    minimum_posts_per_variant: int = Field(ge=2, le=100)
    guardrail_metric: str = Field(min_length=3, max_length=100)
    guardrail_threshold: float
    stop_rule: str = Field(min_length=10, max_length=1_000)
    measurement_mode: MeasurementMode = "youtube_derived"
    status: ExperimentStatus = "draft"

    @model_validator(mode="after")
    def validate_measurement_contract(self) -> "ExperimentRegistration":
        if self.measurement_mode == "manual_review" and (
            self.primary_metric != "human_quality_score"
            or self.guardrail_metric != "approval_rate"
            or not 0 <= self.guardrail_threshold <= 1
        ):
            raise ValueError(
                "manual review requires human_quality_score, approval_rate, "
                "and a 0..1 guardrail threshold"
            )
        return self


class CreativeExperimentStore:
    """Keep assignment immutable and attach only the settled 72-hour result."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        path: Path | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        requested = (path or self.settings.creative_experiment_ledger_path).expanduser()
        self.requested_path = requested
        self.path = dedicated_storage_path(requested, "ledgers")
        self._prepare_database()

    def record_publication(
        self,
        *,
        experiment_id: str,
        variant: CreativeVariant,
        thread_id: str,
        video_id: str,
        source_key: str,
        origin_account: str,
        hook_text: str,
        published_at: datetime | None = None,
    ) -> bool:
        if variant not in {"highlight", "analysis"}:
            raise ValueError("unsupported creative experiment variant")
        if not self.is_approved(experiment_id):
            raise ValueError("creative experiment is not explicitly approved")
        instant = published_at or datetime.now(timezone.utc)
        if instant.tzinfo is None:
            raise ValueError("creative publication timestamp must be timezone-aware")
        with self._connection() as connection:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO creative_experiment_posts (
                    experiment_id, variant, thread_id, video_id,
                    destination_platform, source_key, origin_account, hook_text,
                    published_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    experiment_id,
                    variant,
                    thread_id[:200],
                    video_id[:300],
                    Platform.YOUTUBE_SHORTS.value,
                    source_key[:600],
                    origin_account.strip().casefold().lstrip("@")[:200],
                    hook_text[:100],
                    instant.astimezone(timezone.utc).isoformat(),
                ),
            )
        return cursor.rowcount == 1

    def preregister(self, registration: ExperimentRegistration) -> ExperimentRegistration:
        """Create the immutable hypothesis and stopping plan in draft state."""

        if registration.status != "draft":
            raise ValueError("new experiment registrations must start as draft")
        now = datetime.now(timezone.utc).isoformat()
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO creative_experiment_registry (
                    experiment_id, hypothesis, primary_metric,
                    minimum_posts_per_variant, guardrail_metric,
                    guardrail_threshold, stop_rule, measurement_mode, status, created_at,
                    approved_at, approved_by
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'draft', ?, NULL, NULL)
                """,
                (
                    registration.experiment_id,
                    registration.hypothesis,
                    registration.primary_metric,
                    registration.minimum_posts_per_variant,
                    registration.guardrail_metric,
                    registration.guardrail_threshold,
                    registration.stop_rule,
                    registration.measurement_mode,
                    now,
                ),
            )
        return registration

    def approve(self, experiment_id: str, *, approved_by: str) -> None:
        if not approved_by.strip():
            raise ValueError("experiment approver is required")
        with self._connection() as connection:
            cursor = connection.execute(
                """
                UPDATE creative_experiment_registry
                SET status = 'approved', approved_at = ?, approved_by = ?
                WHERE experiment_id = ? AND status = 'draft'
                """,
                (datetime.now(timezone.utc).isoformat(), approved_by.strip(), experiment_id),
            )
        if cursor.rowcount != 1:
            raise ValueError("experiment is missing or is not awaiting approval")

    def transition(self, experiment_id: str, *, status: Literal["running", "stopped", "completed"]) -> None:
        allowed_from = {
            "running": ("approved",),
            "stopped": ("approved", "running"),
            "completed": ("running",),
        }
        placeholders = ",".join("?" for _ in allowed_from[status])
        with self._connection() as connection:
            cursor = connection.execute(
                f"UPDATE creative_experiment_registry SET status = ? "  # noqa: S608
                f"WHERE experiment_id = ? AND status IN ({placeholders})",
                (status, experiment_id, *allowed_from[status]),
            )
        if cursor.rowcount != 1:
            raise ValueError("invalid experiment status transition")

    def registration(self, experiment_id: str) -> dict[str, object] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM creative_experiment_registry WHERE experiment_id = ?",
                (experiment_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def is_approved(self, experiment_id: str) -> bool:
        registration = self.registration(experiment_id)
        return bool(
            registration and registration["status"] in {"approved", "running"}
        )

    def record_outcome(
        self,
        *,
        video_id: str,
        views: int,
        subscribers_gained: int,
        average_view_percentage: float | None,
        comments: int,
        settled_at: datetime | None = None,
    ) -> bool:
        if min(views, subscribers_gained, comments) < 0:
            raise ValueError("creative experiment outcomes cannot be negative")
        if average_view_percentage is not None and not (
            0 <= average_view_percentage <= 200
        ):
            raise ValueError("creative retention outcome is out of range")
        retention = (
            average_view_percentage / 100.0
            if average_view_percentage is not None
            else None
        )
        instant = settled_at or datetime.now(timezone.utc)
        if instant.tzinfo is None:
            raise ValueError("creative outcome timestamp must be timezone-aware")
        with self._connection() as connection:
            cursor = connection.execute(
                """
                UPDATE creative_experiment_posts
                SET views = ?, subscribers_gained = ?, retention = ?, comments = ?,
                    settled_at = ?
                WHERE video_id = ? AND settled_at IS NULL
                """,
                (
                    views,
                    subscribers_gained,
                    retention,
                    comments,
                    instant.astimezone(timezone.utc).isoformat(),
                    video_id,
                ),
            )
        return cursor.rowcount == 1

    def record_manual_review(
        self,
        *,
        experiment_id: str,
        variant: CreativeVariant,
        artifact_id: str,
        reviewer: str,
        quality_score: float,
        approved: bool,
        rights_ok: bool,
        reviewed_at: datetime | None = None,
    ) -> bool:
        """Attach a bounded human review without publishing or deriving metrics."""

        registration = self.registration(experiment_id)
        if registration is None or registration["measurement_mode"] != "manual_review":
            raise ValueError("experiment is not registered for manual review")
        if not self.is_approved(experiment_id):
            raise ValueError("creative experiment is not explicitly approved")
        if variant not in {"highlight", "analysis"}:
            raise ValueError("unsupported creative experiment variant")
        if not artifact_id.strip() or not reviewer.strip():
            raise ValueError("artifact id and reviewer are required")
        if not 1 <= quality_score <= 5:
            raise ValueError("manual quality score must be between 1 and 5")
        instant = reviewed_at or datetime.now(timezone.utc)
        if instant.tzinfo is None:
            raise ValueError("manual review timestamp must be timezone-aware")
        with self._connection() as connection:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO creative_experiment_reviews (
                    experiment_id, variant, artifact_id, reviewer,
                    quality_score, approved, rights_ok, reviewed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    experiment_id,
                    variant,
                    artifact_id.strip()[:300],
                    reviewer.strip()[:100],
                    round(float(quality_score), 3),
                    int(approved),
                    int(rights_ok),
                    instant.astimezone(timezone.utc).isoformat(),
                ),
            )
        return cursor.rowcount == 1

    def summary(self, *, experiment_id: str | None = None) -> dict[str, Any]:
        selected_id = experiment_id or self.settings.creative_experiment_id
        registration = self.registration(selected_id)
        if registration is not None and registration["measurement_mode"] == "manual_review":
            return self._manual_review_summary(selected_id, registration)
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT variant, COUNT(*) AS published,
                       SUM(CASE WHEN settled_at IS NOT NULL THEN 1 ELSE 0 END) AS settled,
                       COALESCE(SUM(views), 0) AS views,
                       COALESCE(SUM(subscribers_gained), 0) AS subscribers,
                       CASE
                           WHEN SUM(
                               CASE WHEN retention IS NOT NULL THEN views ELSE 0 END
                           ) > 0
                           THEN SUM(
                               CASE WHEN retention IS NOT NULL
                                   THEN retention * views ELSE 0 END
                           ) * 1.0 / SUM(
                               CASE WHEN retention IS NOT NULL THEN views ELSE 0 END
                           )
                           ELSE NULL
                       END AS retention,
                       COALESCE(SUM(comments), 0) AS comments
                FROM creative_experiment_posts
                WHERE experiment_id = ?
                GROUP BY variant
                """,
                (selected_id,),
            ).fetchall()
        derived_allowed = self.settings.youtube_derived_metrics_compliance_accepted
        variants: dict[str, dict[str, Any]] = {}
        for row in rows:
            views = int(row["views"] or 0)
            subscribers = int(row["subscribers"] or 0)
            variants[str(row["variant"])] = {
                "published": int(row["published"]),
                "settled": int(row["settled"] or 0),
                "views": views,
                "subscribers": subscribers,
                "subscriber_conversion": (
                    subscribers / views if views and derived_allowed else None
                ),
                "conversion_target_met": (
                    subscribers / views
                    >= self.settings.creative_subscriber_conversion_target
                    if views and derived_allowed
                    else None
                ),
                "retention": (
                    float(row["retention"])
                    if row["retention"] is not None and derived_allowed
                    else None
                ),
                "comments": int(row["comments"] or 0),
            }
        minimum = (
            int(registration["minimum_posts_per_variant"])
            if registration is not None
            else self.settings.creative_experiment_minimum_posts_per_variant
        )
        ready = all(
            variants.get(variant, {}).get("settled", 0) >= minimum
            for variant in ("highlight", "analysis")
        )
        eligible = {
            variant: values
            for variant, values in variants.items()
            if values["retention"] is not None
            and values["retention"] >= self.settings.creative_retention_guardrail
            and values["subscriber_conversion"] is not None
        }
        winner = None
        governance_ready = bool(
            registration and registration["status"] in {"approved", "running", "completed"}
        )
        if ready and eligible and derived_allowed and governance_ready:
            winner = max(
                eligible,
                key=lambda variant: eligible[variant]["subscriber_conversion"],
            )
        return {
            "enabled": self.settings.creative_experiment_enabled,
            "experiment_id": selected_id,
            "status": (
                "preregistration_required"
                if registration is None
                else "awaiting_approval"
                if registration["status"] == "draft"
                else "stopped"
                if registration["status"] == "stopped"
                else "completed"
                if registration["status"] == "completed"
                else "ready"
                if ready
                else "collecting"
            ),
            "governance": registration,
            "minimum_posts_per_variant": minimum,
            "conversion_target": self.settings.creative_subscriber_conversion_target,
            "retention_guardrail": self.settings.creative_retention_guardrail,
            "variants": variants,
            "winner": winner,
            "derived_metrics_available": derived_allowed,
            "derived_metrics_label": (
                "Independently calculated; not supplied by YouTube."
                if derived_allowed
                else None
            ),
        }

    def _manual_review_summary(
        self,
        experiment_id: str,
        registration: dict[str, object],
    ) -> dict[str, Any]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT variant, COUNT(DISTINCT artifact_id) AS reviewed,
                       AVG(quality_score) AS quality_score,
                       AVG(approved) AS approval_rate,
                       SUM(CASE WHEN rights_ok = 0 THEN 1 ELSE 0 END) AS rights_failures
                FROM creative_experiment_reviews
                WHERE experiment_id = ?
                GROUP BY variant
                """,
                (experiment_id,),
            ).fetchall()
        variants = {
            str(row["variant"]): {
                "reviewed": int(row["reviewed"]),
                "quality_score": round(float(row["quality_score"]), 4),
                "approval_rate": round(float(row["approval_rate"]), 4),
                "rights_failures": int(row["rights_failures"] or 0),
            }
            for row in rows
        }
        minimum = int(registration["minimum_posts_per_variant"])
        ready = all(
            variants.get(variant, {}).get("reviewed", 0) >= minimum
            for variant in ("highlight", "analysis")
        )
        threshold = float(registration["guardrail_threshold"])
        eligible = {
            variant: values
            for variant, values in variants.items()
            if values["approval_rate"] >= threshold and values["rights_failures"] == 0
        }
        governance_ready = registration["status"] in {
            "approved",
            "running",
            "completed",
        }
        winner = (
            max(
                eligible,
                key=lambda variant: (
                    eligible[variant]["quality_score"],
                    eligible[variant]["approval_rate"],
                ),
            )
            if ready and eligible and governance_ready
            else None
        )
        return {
            "enabled": self.settings.creative_experiment_enabled,
            "experiment_id": experiment_id,
            "status": (
                "awaiting_approval"
                if registration["status"] == "draft"
                else "stopped"
                if registration["status"] == "stopped"
                else "completed"
                if registration["status"] == "completed"
                else "ready"
                if ready
                else "collecting"
            ),
            "governance": registration,
            "measurement_mode": "manual_review",
            "minimum_reviews_per_variant": minimum,
            "approval_guardrail": threshold,
            "variants": variants,
            "winner": winner,
            "derived_metrics_available": False,
            "derived_metrics_label": None,
        }

    def delete_video_ids(self, video_ids: set[str]) -> int:
        """Delete experiment projections for unavailable YouTube videos."""

        normalized = sorted(video_id[:300] for video_id in video_ids if video_id)
        if not normalized:
            return 0
        placeholders = ",".join("?" for _ in normalized)
        with self._connection() as connection:
            cursor = connection.execute(
                f"DELETE FROM creative_experiment_posts "  # noqa: S608
                f"WHERE video_id IN ({placeholders})",
                normalized,
            )
        return cursor.rowcount

    def delete_published_before(self, cutoff: datetime) -> int:
        """Delete experiment rows outside the YouTube retention window."""

        if cutoff.tzinfo is None:
            raise ValueError("YouTube retention cutoff must be timezone-aware")
        with self._connection() as connection:
            cursor = connection.execute(
                "DELETE FROM creative_experiment_posts WHERE published_at < ?",
                (cutoff.astimezone(timezone.utc).isoformat(),),
            )
        return cursor.rowcount

    def delete_all(self) -> int:
        """Delete every locally stored YouTube experiment projection."""

        with self._connection() as connection:
            cursor = connection.execute("DELETE FROM creative_experiment_posts")
        return cursor.rowcount

    def _prepare_database(self) -> None:
        ensure_dedicated_storage_directory(self.requested_path.parent, "ledgers")
        migrate_legacy_sqlite(self.requested_path, self.path, category="ledgers")
        secure_private_file(self.path, category="ledgers")
        with self._connection() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS creative_experiment_posts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    experiment_id TEXT NOT NULL,
                    variant TEXT NOT NULL CHECK (variant IN ('highlight', 'analysis')),
                    thread_id TEXT NOT NULL UNIQUE,
                    video_id TEXT NOT NULL UNIQUE,
                    destination_platform TEXT NOT NULL,
                    source_key TEXT NOT NULL,
                    origin_account TEXT NOT NULL,
                    hook_text TEXT NOT NULL,
                    published_at TEXT NOT NULL,
                    views INTEGER,
                    subscribers_gained INTEGER,
                    retention REAL,
                    comments INTEGER,
                    settled_at TEXT
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS creative_experiment_registry (
                    experiment_id TEXT PRIMARY KEY,
                    hypothesis TEXT NOT NULL,
                    primary_metric TEXT NOT NULL,
                    minimum_posts_per_variant INTEGER NOT NULL,
                    guardrail_metric TEXT NOT NULL,
                    guardrail_threshold REAL NOT NULL,
                    stop_rule TEXT NOT NULL,
                    measurement_mode TEXT NOT NULL DEFAULT 'youtube_derived' CHECK(
                        measurement_mode IN ('youtube_derived', 'manual_review')
                    ),
                    status TEXT NOT NULL CHECK(status IN (
                        'draft','approved','running','stopped','completed'
                    )),
                    created_at TEXT NOT NULL,
                    approved_at TEXT,
                    approved_by TEXT
                )
                """
            )
            columns = {
                str(row["name"])
                for row in connection.execute(
                    "PRAGMA table_info(creative_experiment_registry)"
                ).fetchall()
            }
            if "measurement_mode" not in columns:
                connection.execute(
                    "ALTER TABLE creative_experiment_registry ADD COLUMN "
                    "measurement_mode TEXT NOT NULL DEFAULT 'youtube_derived'"
                )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS creative_experiment_reviews (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    experiment_id TEXT NOT NULL,
                    variant TEXT NOT NULL CHECK (variant IN ('highlight', 'analysis')),
                    artifact_id TEXT NOT NULL,
                    reviewer TEXT NOT NULL,
                    quality_score REAL NOT NULL CHECK (quality_score BETWEEN 1 AND 5),
                    approved INTEGER NOT NULL CHECK (approved IN (0, 1)),
                    rights_ok INTEGER NOT NULL CHECK (rights_ok IN (0, 1)),
                    reviewed_at TEXT NOT NULL,
                    UNIQUE (experiment_id, artifact_id, reviewer)
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS creative_experiment_variant_idx
                ON creative_experiment_posts (experiment_id, variant, settled_at)
                """
            )

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        self._tighten_sidecar_permissions()
        connection = sqlite3.connect(self.path, timeout=30, isolation_level=None)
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


__all__ = [
    "CreativeExperimentStore",
    "CreativeVariant",
    "ExperimentRegistration",
    "MeasurementMode",
]
