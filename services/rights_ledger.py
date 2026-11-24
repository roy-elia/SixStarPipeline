"""Private permission ledger used to gate live cross-platform publication."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Iterator
from uuid import uuid4

from pydantic import Field, field_validator, model_validator

from models import Platform, StrictSchema
from services.checkpoint_security import (
    dedicated_storage_path,
    ensure_dedicated_storage_directory,
    migrate_legacy_sqlite,
    secure_private_file,
)

if TYPE_CHECKING:
    from config import Settings


def _is_naive_timestamp(value: str) -> bool:
    """Return whether a stored timestamp is unparseable or lacks a timezone."""

    try:
        return datetime.fromisoformat(value).tzinfo is None
    except (TypeError, ValueError):
        return True


def _is_placeholder_evidence(value: str) -> bool:
    """Recognize the legacy sentinel that never represented permission evidence."""

    return value.strip().casefold() == "fill in"


class RightsGrant(StrictSchema):
    """A documented permission grant for one source account."""

    grant_id: str = Field(
        default_factory=lambda: uuid4().hex,
        min_length=16,
        max_length=64,
        description="Opaque identifier for this permission record.",
    )
    supplements_grant_id: str | None = Field(
        default=None,
        min_length=16,
        max_length=64,
        description=(
            "Earlier immutable grant whose cited evidence this record clarifies "
            "without rewriting the original record."
        ),
    )
    source_account: str = Field(
        ...,
        min_length=1,
        max_length=200,
        description="Source account whose videos are covered by the permission.",
    )
    source_platform: Platform = Field(
        ...,
        description="Platform on which the covered source account publishes.",
    )
    destination_platforms: frozenset[Platform] = Field(
        ...,
        min_length=1,
        description="Destinations to which the source may be republished.",
    )
    licensor: str = Field(
        ...,
        min_length=1,
        max_length=300,
        description="Person or organization that granted the permission.",
    )
    evidence_reference: str = Field(
        ...,
        min_length=1,
        max_length=1_000,
        description="Non-secret reference to the permission evidence or agreement.",
    )
    valid_from: datetime = Field(
        ...,
        description="UTC-aware time from which the permission is effective.",
    )
    valid_until: datetime = Field(
        ...,
        description="UTC-aware time at which the permission expires.",
    )
    territories: frozenset[str] = Field(
        ...,
        min_length=1,
        max_length=50,
        description="Territories covered by the permission.",
    )
    derivative_edits_allowed: bool = Field(
        ...,
        description="Whether reframing, clipping, captions, and other edits are allowed.",
    )
    watermark_removal_allowed: bool = Field(
        default=False,
        description=(
            "Whether the agreement explicitly permits removing or replacing the "
            "source creator's identifying watermark. Ordinary derivative-edit "
            "permission does not imply this permission."
        ),
    )
    commercial_use_allowed: bool = Field(
        ...,
        description="Whether monetized or promotional publication is allowed.",
    )
    audio_cleared: bool = Field(
        ...,
        description="Whether the source audio is cleared for the destinations.",
    )
    graphics_cleared: bool = Field(
        ...,
        description="Whether visible broadcast and third-party graphics are cleared.",
    )
    attribution_required: bool = Field(
        default=False,
        description="Whether the permission obliges published posts to credit the source.",
    )
    attribution_text: str | None = Field(
        default=None,
        max_length=200,
        description="Exact operator-authored credit line to publish with the post.",
    )
    revoked_at: datetime | None = Field(
        default=None,
        description="UTC-aware revocation time, when the grant has been withdrawn.",
    )

    @field_validator("source_account")
    @classmethod
    def normalize_account(cls, value: str) -> str:
        return value.casefold().lstrip("@")

    @field_validator("valid_from", "valid_until", "revoked_at")
    @classmethod
    def require_timezone(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.tzinfo is None:
            raise ValueError("permission timestamps must include a timezone")
        return value

    @field_validator("territories")
    @classmethod
    def normalize_territories(cls, value: frozenset[str]) -> frozenset[str]:
        normalized = frozenset(item.strip().casefold() for item in value if item.strip())
        if not normalized:
            raise ValueError("at least one territory is required")
        return normalized

    @model_validator(mode="after")
    def validate_window(self) -> "RightsGrant":
        if self.valid_until <= self.valid_from:
            raise ValueError("valid_until must be after valid_from")
        if self.source_platform in self.destination_platforms:
            raise ValueError("source and destination platforms must be different")
        if self.supplements_grant_id == self.grant_id:
            raise ValueError("a permission grant cannot supplement itself")
        return self

    @model_validator(mode="after")
    def validate_attribution(self) -> "RightsGrant":
        """Keep an attribution condition and its exact credit line inseparable."""

        if self.attribution_required and not (self.attribution_text or "").strip():
            raise ValueError("attribution_required permissions must carry attribution_text")
        if self.attribution_text is not None and not self.attribution_required:
            raise ValueError("attribution_text requires attribution_required")
        return self

    @property
    def has_placeholder_evidence(self) -> bool:
        """Return whether the grant still carries a legacy placeholder."""

        return _is_placeholder_evidence(self.licensor) or _is_placeholder_evidence(
            self.evidence_reference
        )

    def is_active_for(
        self,
        destination_platform: Platform,
        *,
        destination_territory: str,
        at: datetime | None = None,
        require_commercial_use: bool = True,
    ) -> bool:
        """Return whether all required rights are active for the destination.

        ``require_commercial_use=False`` is only for a channel that is configured
        as unmonetized; see ``Settings.rights_require_commercial_use``.
        """

        checked_at = at or datetime.now(timezone.utc)
        if checked_at.tzinfo is None:
            raise ValueError("rights check timestamp must include a timezone")
        territory = destination_territory.strip().casefold()
        if not territory:
            raise ValueError("destination territory must be explicit")
        return (
            self.revoked_at is None
            and not self.has_placeholder_evidence
            and self.valid_from <= checked_at < self.valid_until
            and destination_platform in self.destination_platforms
            and ("worldwide" in self.territories or territory in self.territories)
            and self.derivative_edits_allowed
            and (self.commercial_use_allowed or not require_commercial_use)
            and self.audio_cleared
            and self.graphics_cleared
        )


class RightsLedger:
    """Persist and verify explicit reuse permissions with fail-closed semantics."""

    def __init__(self, path: Path, *, require_commercial_use: bool = True) -> None:
        self.requested_path = path.expanduser()
        self.require_commercial_use = require_commercial_use
        self.path = dedicated_storage_path(self.requested_path, "ledgers")
        self._prepare_database()

    @classmethod
    def from_settings(cls, settings: Settings) -> RightsLedger:
        """Open the configured ledger with the channel's commercial-use rule."""

        return cls(
            settings.rights_ledger_path,
            require_commercial_use=settings.rights_require_commercial_use,
        )

    def add(self, grant: RightsGrant) -> RightsGrant:
        """Add an immutable permission grant."""

        payload = grant.model_dump(mode="json")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO rights_grants (
                    grant_id, source_account, source_platform, grant_json,
                    valid_from, valid_until, revoked_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    grant.grant_id,
                    grant.source_account,
                    grant.source_platform.value,
                    json.dumps(payload, sort_keys=True, separators=(",", ":")),
                    grant.valid_from.astimezone(timezone.utc).isoformat(),
                    grant.valid_until.astimezone(timezone.utc).isoformat(),
                    None,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            connection.commit()
        return grant

    def revoke(self, grant_id: str, *, at: datetime | None = None) -> RightsGrant:
        """Revoke a grant without deleting its audit history."""

        revoked_at = at or datetime.now(timezone.utc)
        if revoked_at.tzinfo is None:
            raise ValueError("revocation timestamp must include a timezone")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT grant_json FROM rights_grants WHERE grant_id = ?",
                (grant_id,),
            ).fetchone()
            if row is None:
                connection.rollback()
                raise KeyError("permission grant was not found")
            grant = RightsGrant.model_validate_json(row["grant_json"]).model_copy(
                update={"revoked_at": revoked_at}
            )
            connection.execute(
                "UPDATE rights_grants SET grant_json = ?, revoked_at = ? WHERE grant_id = ?",
                (
                    grant.model_dump_json(),
                    revoked_at.astimezone(timezone.utc).isoformat(),
                    grant_id,
                ),
            )
            connection.commit()
        return grant

    def add_watermark_removal_authorization(self, grant_id: str) -> RightsGrant:
        """Append an explicit clarification without rewriting the cited grant.

        The operator uses this only after confirming that the original grant's
        existing evidence already permits removal or replacement of the source
        creator's watermark. Repeating the operation returns the same appended
        record rather than creating duplicate authorizations.
        """

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT grant_json FROM rights_grants WHERE grant_id = ?",
                (grant_id,),
            ).fetchone()
            if row is None:
                connection.rollback()
                raise KeyError("permission grant was not found")
            original = RightsGrant.model_validate_json(row["grant_json"])
            if original.revoked_at is not None:
                connection.rollback()
                raise PermissionError("revoked permission cannot be supplemented")
            if original.watermark_removal_allowed:
                connection.rollback()
                return original

            existing_rows = connection.execute(
                "SELECT grant_json FROM rights_grants WHERE revoked_at IS NULL"
            ).fetchall()
            for existing_row in existing_rows:
                existing = RightsGrant.model_validate_json(existing_row["grant_json"])
                if (
                    existing.supplements_grant_id == original.grant_id
                    and existing.watermark_removal_allowed
                ):
                    connection.rollback()
                    return existing

            clarified = original.model_copy(
                update={
                    "grant_id": uuid4().hex,
                    "supplements_grant_id": original.grant_id,
                    "watermark_removal_allowed": True,
                    "revoked_at": None,
                }
            )
            connection.execute(
                """
                INSERT INTO rights_grants (
                    grant_id, source_account, source_platform, grant_json,
                    valid_from, valid_until, revoked_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clarified.grant_id,
                    clarified.source_account,
                    clarified.source_platform.value,
                    clarified.model_dump_json(),
                    clarified.valid_from.astimezone(timezone.utc).isoformat(),
                    clarified.valid_until.astimezone(timezone.utc).isoformat(),
                    None,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            connection.commit()
        return clarified

    def list_grants(self, *, include_revoked: bool = True) -> list[RightsGrant]:
        """Return permission records ordered newest first."""

        query = "SELECT grant_json FROM rights_grants"
        if not include_revoked:
            query += " WHERE revoked_at IS NULL"
        query += " ORDER BY created_at DESC"
        with self._connection() as connection:
            rows = connection.execute(query).fetchall()
        return [RightsGrant.model_validate_json(row["grant_json"]) for row in rows]

    def grants_with_naive_created_at(self) -> list[dict[str, str | None]]:
        """Return rows whose created_at lacks a timezone, read-only.

        Every sanctioned write goes through add(), which stores an aware
        ISO-8601 created_at. A naive timestamp therefore marks a row that was
        inserted outside the RightsGrant validators and has to be re-issued
        deliberately rather than trusted.
        """

        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT grant_id, source_account, source_platform, created_at, revoked_at
                FROM rights_grants ORDER BY created_at DESC
                """
            ).fetchall()
        return [dict(row) for row in rows if _is_naive_timestamp(row["created_at"])]

    def active_grants_with_placeholder_evidence(self) -> list[RightsGrant]:
        """Return active legacy rows whose licensor or evidence was never completed."""

        return [
            grant
            for grant in self.list_grants(include_revoked=False)
            if grant.has_placeholder_evidence
        ]

    def active_grant_for(
        self,
        *,
        source_account: str,
        source_platform: Platform,
        destination_platform: Platform,
        destination_territory: str,
        watermark_removal_required: bool = False,
        at: datetime | None = None,
    ) -> RightsGrant | None:
        """Return the first complete active grant for a route and source account."""

        normalized = source_account.casefold().lstrip("@")
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT grant_json FROM rights_grants
                WHERE source_account = ? AND source_platform = ? AND revoked_at IS NULL
                ORDER BY valid_until DESC
                """,
                (normalized, source_platform.value),
            ).fetchall()
        for row in rows:
            grant = RightsGrant.model_validate_json(row["grant_json"])
            if grant.is_active_for(
                destination_platform,
                destination_territory=destination_territory,
                at=at,
                require_commercial_use=self.require_commercial_use,
            ) and (
                not watermark_removal_required or grant.watermark_removal_allowed
            ):
                return grant
        return None

    def require_active_grant(
        self,
        *,
        source_account: str,
        source_platform: Platform,
        destination_platform: Platform,
        destination_territory: str,
        at: datetime | None = None,
    ) -> RightsGrant:
        """Return a qualifying grant or fail before an external side effect."""

        grant = self.active_grant_for(
            source_account=source_account,
            source_platform=source_platform,
            destination_platform=destination_platform,
            destination_territory=destination_territory,
            at=at,
        )
        if grant is None:
            raise PermissionError(
                "no active permission covers this source, destination platform, "
                "destination territory, editing, audio, graphics"
                + (", and commercial use" if self.require_commercial_use else "")
            )
        return grant

    def has_any_active_route_grant(
        self,
        *,
        source_platform: Platform,
        destination_platform: Platform,
        destination_territory: str,
        at: datetime | None = None,
    ) -> bool:
        """Return whether the ledger has at least one active grant for a route."""

        return any(
            grant.source_platform == source_platform
            and grant.is_active_for(
                destination_platform,
                destination_territory=destination_territory,
                at=at,
                require_commercial_use=self.require_commercial_use,
            )
            for grant in self.list_grants(include_revoked=False)
        )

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
                CREATE TABLE IF NOT EXISTS rights_grants (
                    grant_id TEXT PRIMARY KEY,
                    source_account TEXT NOT NULL,
                    source_platform TEXT NOT NULL,
                    grant_json TEXT NOT NULL,
                    valid_from TEXT NOT NULL,
                    valid_until TEXT NOT NULL,
                    revoked_at TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS rights_route_idx
                ON rights_grants (source_account, source_platform, revoked_at)
                """
            )

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        self._secure_database_files()
        connection = sqlite3.connect(
            self.path,
            timeout=30,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 30000")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = FULL")
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            yield connection
        finally:
            connection.close()
            self._secure_database_files()

    def _secure_database_files(self) -> None:
        secure_private_file(self.path, category="ledgers")
        secure_private_file(Path(f"{self.path}-wal"), category="ledgers")
        secure_private_file(Path(f"{self.path}-shm"), category="ledgers")
