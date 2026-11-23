"""Manage licensing outreach; never writes publication rights grants."""

from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path

from config import get_settings
from services.rights_outreach import (
    RightsCorrespondence,
    RightsOutreach,
    RightsOutreachLedger,
    evidence_sha256,
)


def _timestamp(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add")
    add.add_argument("--source-account", required=True)
    add.add_argument("--organization", required=True)
    add.add_argument("--contact-email", required=True)
    add.add_argument("--follow-up-at")
    update = commands.add_parser("update")
    update.add_argument("outreach_id")
    update.add_argument("--status", required=True, choices=("drafted", "sent", "replied", "closed"))
    update.add_argument("--restrictions")
    update.add_argument("--evidence-reference")
    update.add_argument("--follow-up-at")
    update.add_argument("--permission-expires-at")
    commands.add_parser("list")
    commands.add_parser("summary")
    correspondence = commands.add_parser("correspondence")
    correspondence.add_argument("outreach_id")
    correspondence.add_argument("--direction", choices=("outgoing", "incoming", "internal"), required=True)
    correspondence.add_argument("--occurred-at", required=True)
    correspondence.add_argument("--summary", required=True)
    correspondence.add_argument("--evidence", type=Path)
    correspondence.add_argument("--evidence-reference")
    timeline = commands.add_parser("timeline")
    timeline.add_argument("outreach_id")
    review = commands.add_parser("review-permission")
    review.add_argument("outreach_id")
    review.add_argument("--reviewed-by", required=True)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    ledger = RightsOutreachLedger(get_settings().rights_outreach_ledger_path)
    if args.command == "add":
        result: object = ledger.add(
            RightsOutreach(
                source_account=args.source_account,
                organization=args.organization,
                contact_email=args.contact_email,
                follow_up_at=_timestamp(args.follow_up_at),
            )
        ).model_dump(mode="json")
    elif args.command == "update":
        result = ledger.update(
            args.outreach_id,
            status=args.status,
            restrictions=args.restrictions,
            evidence_reference=args.evidence_reference,
            follow_up_at=_timestamp(args.follow_up_at),
            permission_expires_at=_timestamp(args.permission_expires_at),
        ).model_dump(mode="json")
    elif args.command == "correspondence":
        if bool(args.evidence) != bool(args.evidence_reference):
            raise ValueError("evidence file and reference must be supplied together")
        result = ledger.add_correspondence(
            RightsCorrespondence(
                outreach_id=args.outreach_id,
                direction=args.direction,
                occurred_at=datetime.fromisoformat(args.occurred_at),
                summary=args.summary,
                evidence_reference=args.evidence_reference,
                evidence_sha256=(evidence_sha256(args.evidence) if args.evidence else None),
            )
        ).model_dump(mode="json")
    elif args.command == "timeline":
        result = [item.model_dump(mode="json") for item in ledger.correspondence(args.outreach_id)]
    elif args.command == "review-permission":
        result = ledger.review_permission(args.outreach_id, reviewed_by=args.reviewed_by)
    elif args.command == "list":
        result = [item.model_dump(mode="json") for item in ledger.list()]
    else:
        result = ledger.summary()
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
