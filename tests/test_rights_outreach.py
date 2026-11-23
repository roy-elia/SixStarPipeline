from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from services.rights_outreach import (
    RightsCorrespondence,
    RightsOutreach,
    RightsOutreachLedger,
)


def test_outreach_workflow_never_creates_a_rights_grant(tmp_path) -> None:
    ledger = RightsOutreachLedger(tmp_path / "rights_outreach.sqlite")
    now = datetime.now(timezone.utc)
    drafted = ledger.add(
        RightsOutreach(
            source_account="@ExampleCreator",
            organization="Example Media",
            contact_email="rights@example.com",
            follow_up_at=now - timedelta(days=1),
        )
    )

    assert ledger.summary(now=now)["follow_ups_due"] == 1
    replied = ledger.update(
        drafted.outreach_id,
        status="replied",
        restrictions="Credit required; no source audio.",
        evidence_reference="NordPass: licensing/example-media/2026-09",
        permission_expires_at=now + timedelta(days=20),
    )

    assert replied.status == "replied"
    closed = ledger.update(drafted.outreach_id, status="closed")
    assert closed.restrictions == "Credit required; no source audio."
    assert closed.evidence_reference == "NordPass: licensing/example-media/2026-09"
    assert ledger.summary(now=now) == {
        "total": 1,
        "counts": {"drafted": 0, "sent": 0, "replied": 0, "closed": 1},
        "follow_ups_due": 0,
        "expiring_30d": 1,
        "expired": 0,
        "reviewable": 0,
    }


def test_duplicate_outreach_is_blocked_and_review_never_creates_grant(tmp_path) -> None:
    ledger = RightsOutreachLedger(tmp_path / "rights_outreach.sqlite")
    now = datetime.now(timezone.utc)
    outreach = ledger.add(
        RightsOutreach(
            source_account="creator",
            organization="Rights Holder",
            contact_email="rights@example.com",
        )
    )
    with pytest.raises(ValueError, match="already exists"):
        ledger.add(
            RightsOutreach(
                source_account="@Creator",
                organization="Rights Holder",
                contact_email="RIGHTS@example.com",
            )
        )
    ledger.update(
        outreach.outreach_id,
        status="replied",
        restrictions="Worldwide derivative and commercial use; cleared audio and graphics.",
        evidence_reference="NordPass:item-1",
        permission_expires_at=now + timedelta(days=90),
    )
    ledger.add_correspondence(
        RightsCorrespondence(
            outreach_id=outreach.outreach_id,
            direction="incoming",
            occurred_at=now,
            summary="Licensor replied with signed permission.",
            evidence_reference="NordPass:item-1",
            evidence_sha256="a" * 64,
        )
    )

    packet = ledger.review_permission(
        outreach.outreach_id,
        reviewed_by="operator",
        now=now,
    )

    assert packet["reviewed"] is True
    assert packet["rights_grant_created"] is False
    assert len(ledger.correspondence(outreach.outreach_id)) == 2
