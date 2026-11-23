"""Track licensing outreach without promoting correspondence into permission."""

from __future__ import annotations

import hashlib
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Literal
from uuid import uuid4

from pydantic import Field, field_validator, model_validator

from models import StrictSchema
from services.checkpoint_security import (
    dedicated_storage_path,
    ensure_dedicated_storage_directory,
    migrate_legacy_sqlite,
    secure_private_file,
)


OutreachStatus = Literal["drafted", "sent", "replied", "closed"]
CorrespondenceDirection = Literal["outgoing", "incoming", "internal"]


class RightsOutreach(StrictSchema):
    outreach_id: str = Field(default_factory=lambda: uuid4().hex, min_length=16)
    source_account: str = Field(min_length=1, max_length=200)
    organization: str = Field(min_length=1, max_length=300)
    contact_email: str = Field(min_length=3, max_length=320)
    status: OutreachStatus = "drafted"
    restrictions: str | None = Field(default=None, max_length=2_000)
    evidence_reference: str | None = Field(default=None, max_length=1_000)
    follow_up_at: datetime | None = None
    permission_expires_at: datetime | None = None

    @field_validator("source_account")
    @classmethod
    def normalize_account(cls, value: str) -> str:
        return value.strip().casefold().lstrip("@")

    @field_validator("contact_email")
    @classmethod
    def validate_email_shape(cls, value: str) -> str:
        normalized = value.strip().casefold()
        if normalized.count("@") != 1 or normalized.startswith("@") or normalized.endswith("@"):
            raise ValueError("contact email is invalid")
        return normalized

    @field_validator("follow_up_at", "permission_expires_at")
    @classmethod
    def require_timezone(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.tzinfo is None:
            raise ValueError("outreach timestamps must include a timezone")
        return value


class RightsCorrespondence(StrictSchema):
    correspondence_id: str = Field(default_factory=lambda: uuid4().hex, min_length=16)
    outreach_id: str = Field(min_length=16, max_length=64)
    direction: CorrespondenceDirection
    occurred_at: datetime
    summary: str = Field(min_length=1, max_length=1_000)
    evidence_reference: str | None = Field(default=None, max_length=1_000)
    evidence_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")

    @field_validator("occurred_at")
    @classmethod
    def require_aware_timestamp(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("correspondence timestamp must include a timezone")
        return value

    @model_validator(mode="after")
    def evidence_fields_are_paired(self) -> "RightsCorrespondence":
        if bool(self.evidence_reference) != bool(self.evidence_sha256):
            raise ValueError("evidence reference and SHA-256 must be supplied together")
        return self


class RightsOutreachLedger:
    """Mutable workflow tracker kept separate from immutable rights grants."""

    def __init__(self, path: Path) -> None:
        self.requested_path = path.expanduser()
        self.path = dedicated_storage_path(self.requested_path, "ledgers")
        self._prepare_database()

    def add(self, outreach: RightsOutreach) -> RightsOutreach:
        now = datetime.now(timezone.utc).isoformat()
        with self._connection() as connection:
            duplicate = connection.execute(
                """
                SELECT outreach_id FROM rights_outreach
                WHERE source_account = ? AND lower(organization) = lower(?)
                  AND contact_email = ?
                  AND status != 'closed'
                LIMIT 1
                """,
                (
                    outreach.source_account,
                    outreach.organization,
                    str(outreach.contact_email),
                ),
            ).fetchone()
            if duplicate is not None:
                raise ValueError("an active outreach record already exists for this contact")
            connection.execute(
                """
                INSERT INTO rights_outreach (
                    outreach_id, source_account, organization, contact_email,
                    status, restrictions, evidence_reference, follow_up_at,
                    permission_expires_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    outreach.outreach_id,
                    outreach.source_account,
                    outreach.organization,
                    str(outreach.contact_email),
                    outreach.status,
                    outreach.restrictions,
                    outreach.evidence_reference,
                    self._iso(outreach.follow_up_at),
                    self._iso(outreach.permission_expires_at),
                    now,
                    now,
                ),
            )
        return outreach

    def update(
        self,
        outreach_id: str,
        *,
        status: OutreachStatus,
        restrictions: str | None = None,
        evidence_reference: str | None = None,
        follow_up_at: datetime | None = None,
        permission_expires_at: datetime | None = None,
    ) -> RightsOutreach:
        current = self.get(outreach_id)
        changes: dict[str, object] = {"status": status}
        optional_changes = {
            "restrictions": restrictions,
            "evidence_reference": evidence_reference,
            "follow_up_at": follow_up_at,
            "permission_expires_at": permission_expires_at,
        }
        changes.update(
            {key: value for key, value in optional_changes.items() if value is not None}
        )
        updated = current.model_copy(update=changes)
        updated = RightsOutreach.model_validate(updated.model_dump())
        with self._connection() as connection:
            connection.execute(
                """
                UPDATE rights_outreach SET status = ?, restrictions = ?,
                    evidence_reference = ?, follow_up_at = ?,
                    permission_expires_at = ?, updated_at = ?
                WHERE outreach_id = ?
                """,
                (
                    updated.status,
                    updated.restrictions,
                    updated.evidence_reference,
                    self._iso(updated.follow_up_at),
                    self._iso(updated.permission_expires_at),
                    datetime.now(timezone.utc).isoformat(),
                    outreach_id,
                ),
            )
        return updated

    def add_correspondence(
        self,
        correspondence: RightsCorrespondence,
    ) -> RightsCorrespondence:
        self.get(correspondence.outreach_id)
        if bool(correspondence.evidence_reference) != bool(
            correspondence.evidence_sha256
        ):
            raise ValueError("evidence reference and SHA-256 must be supplied together")
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO rights_correspondence (
                    correspondence_id, outreach_id, direction, occurred_at,
                    summary, evidence_reference, evidence_sha256
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    correspondence.correspondence_id,
                    correspondence.outreach_id,
                    correspondence.direction,
                    correspondence.occurred_at.astimezone(timezone.utc).isoformat(),
                    correspondence.summary,
                    correspondence.evidence_reference,
                    correspondence.evidence_sha256,
                ),
            )
        return correspondence

    def correspondence(self, outreach_id: str) -> list[RightsCorrespondence]:
        self.get(outreach_id)
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM rights_correspondence
                WHERE outreach_id = ? ORDER BY occurred_at, correspondence_id
                """,
                (outreach_id,),
            ).fetchall()
        return [
            RightsCorrespondence(
                correspondence_id=row["correspondence_id"],
                outreach_id=row["outreach_id"],
                direction=row["direction"],
                occurred_at=datetime.fromisoformat(row["occurred_at"]),
                summary=row["summary"],
                evidence_reference=row["evidence_reference"],
                evidence_sha256=row["evidence_sha256"],
            )
            for row in rows
        ]

    def review_permission(
        self,
        outreach_id: str,
        *,
        reviewed_by: str,
        now: datetime | None = None,
    ) -> dict[str, object]:
        """Produce a reviewed grant candidate without writing the rights ledger."""

        instant = now or datetime.now(timezone.utc)
        if instant.tzinfo is None:
            raise ValueError("review timestamp must include a timezone")
        if not reviewed_by.strip():
            raise ValueError("permission reviewer is required")
        outreach = self.get(outreach_id)
        if outreach.status != "replied":
            raise ValueError("permission can be reviewed only after a reply")
        if not outreach.restrictions or not outreach.evidence_reference:
            raise ValueError("restrictions and evidence reference must be recorded")
        if (
            outreach.permission_expires_at is None
            or outreach.permission_expires_at <= instant
        ):
            raise ValueError("a future permission expiry is required")
        evidence = next(
            (
                item
                for item in reversed(self.correspondence(outreach_id))
                if item.direction == "incoming" and item.evidence_sha256
            ),
            None,
        )
        if evidence is None:
            raise ValueError("hashed incoming permission evidence is required")
        review = RightsCorrespondence(
            outreach_id=outreach_id,
            direction="internal",
            occurred_at=instant,
            summary=f"Permission reviewed by {reviewed_by.strip()}; grant not created.",
            evidence_reference=evidence.evidence_reference,
            evidence_sha256=evidence.evidence_sha256,
        )
        self.add_correspondence(review)
        return {
            "reviewed": True,
            "reviewed_by": reviewed_by.strip(),
            "outreach_id": outreach_id,
            "source_account": outreach.source_account,
            "licensor": outreach.organization,
            "evidence_reference": outreach.evidence_reference,
            "evidence_sha256": evidence.evidence_sha256,
            "restrictions": outreach.restrictions,
            "valid_until": outreach.permission_expires_at.isoformat(),
            "rights_grant_created": False,
        }

    def get(self, outreach_id: str) -> RightsOutreach:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM rights_outreach WHERE outreach_id = ?",
                (outreach_id,),
            ).fetchone()
        if row is None:
            raise KeyError("outreach record was not found")
        return self._from_row(row)

    def list(self) -> list[RightsOutreach]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM rights_outreach ORDER BY updated_at DESC"
            ).fetchall()
        return [self._from_row(row) for row in rows]

    def summary(self, *, now: datetime | None = None) -> dict[str, object]:
        instant = now or datetime.now(timezone.utc)
        if instant.tzinfo is None:
            raise ValueError("summary timestamp must include a timezone")
        records = self.list()
        counts = {status: 0 for status in ("drafted", "sent", "replied", "closed")}
        due = 0
        expiring = 0
        expired = 0
        for record in records:
            counts[record.status] += 1
            due += bool(
                record.follow_up_at
                and record.follow_up_at <= instant
                and record.status not in {"replied", "closed"}
            )
            expiring += bool(
                record.permission_expires_at
                and instant <= record.permission_expires_at
                and (record.permission_expires_at - instant).days <= 30
            )
            expired += bool(
                record.permission_expires_at
                and record.permission_expires_at < instant
            )
        with self._connection() as connection:
            reviewable_row = connection.execute(
                """
                SELECT COUNT(*) AS total FROM rights_outreach o
                WHERE o.status = 'replied'
                  AND o.restrictions IS NOT NULL
                  AND o.evidence_reference IS NOT NULL
                  AND o.permission_expires_at > ?
                  AND EXISTS (
                      SELECT 1 FROM rights_correspondence c
                      WHERE c.outreach_id = o.outreach_id
                        AND c.direction = 'incoming'
                        AND c.evidence_sha256 IS NOT NULL
                  )
                """,
                (instant.astimezone(timezone.utc).isoformat(),),
            ).fetchone()
        reviewable = int(reviewable_row["total"] or 0)
        return {
            "total": len(records),
            "counts": counts,
            "follow_ups_due": due,
            "expiring_30d": expiring,
            "expired": expired,
            "reviewable": reviewable,
        }

    def _prepare_database(self) -> None:
        ensure_dedicated_storage_directory(self.requested_path.parent, "ledgers")
        migrate_legacy_sqlite(self.requested_path, self.path, category="ledgers")
        with self._connection() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS rights_outreach (
                    outreach_id TEXT PRIMARY KEY,
                    source_account TEXT NOT NULL,
                    organization TEXT NOT NULL,
                    contact_email TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('drafted','sent','replied','closed')),
                    restrictions TEXT,
                    evidence_reference TEXT,
                    follow_up_at TEXT,
                    permission_expires_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS rights_correspondence (
                    correspondence_id TEXT PRIMARY KEY,
                    outreach_id TEXT NOT NULL REFERENCES rights_outreach(outreach_id),
                    direction TEXT NOT NULL CHECK(direction IN ('outgoing','incoming','internal')),
                    occurred_at TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    evidence_reference TEXT,
                    evidence_sha256 TEXT
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS rights_correspondence_timeline_idx
                ON rights_correspondence (outreach_id, occurred_at)
                """
            )
        secure_private_file(self.path, category="ledgers")

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        try:
            yield connection
            connection.commit()
        finally:
            connection.close()

    @staticmethod
    def _iso(value: datetime | None) -> str | None:
        return value.astimezone(timezone.utc).isoformat() if value else None

    @staticmethod
    def _from_row(row: sqlite3.Row) -> RightsOutreach:
        return RightsOutreach(
            outreach_id=row["outreach_id"],
            source_account=row["source_account"],
            organization=row["organization"],
            contact_email=row["contact_email"],
            status=row["status"],
            restrictions=row["restrictions"],
            evidence_reference=row["evidence_reference"],
            follow_up_at=(datetime.fromisoformat(row["follow_up_at"]) if row["follow_up_at"] else None),
            permission_expires_at=(datetime.fromisoformat(row["permission_expires_at"]) if row["permission_expires_at"] else None),
        )


def evidence_sha256(path: Path) -> str:
    """Hash a regular evidence file without storing its contents in SQLite."""

    requested = path.expanduser()
    if requested.is_symlink() or not requested.is_file():
        raise ValueError("permission evidence must be a regular file")
    digest = hashlib.sha256()
    with requested.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
