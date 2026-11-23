"""CLI for managing the private source-permission ledger."""

from __future__ import annotations

import argparse
import json
from datetime import datetime

from config import get_settings
from models import Platform
from services.rights_ledger import RightsGrant, RightsLedger


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Manage documented source permissions.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    add = subparsers.add_parser("add", help="Add a permission grant.")
    add.add_argument("--source-account", required=True)
    add.add_argument("--source-platform", required=True, choices=[p.value for p in Platform])
    add.add_argument(
        "--destination-platform",
        required=True,
        action="append",
        choices=[p.value for p in Platform],
    )
    add.add_argument("--licensor", required=True)
    add.add_argument("--evidence-reference", required=True)
    add.add_argument("--valid-from", required=True, help="ISO-8601 timestamp with timezone.")
    add.add_argument("--valid-until", required=True, help="ISO-8601 timestamp with timezone.")
    add.add_argument(
        "--territory",
        required=True,
        action="append",
        help="Covered territory; repeat for multiple values or pass 'worldwide'.",
    )
    add.add_argument("--derivative-edits-allowed", action="store_true")
    add.add_argument(
        "--watermark-removal-allowed",
        action="store_true",
        help=(
            "Record that the agreement explicitly permits removing or replacing "
            "the source creator's watermark."
        ),
    )
    add.add_argument("--commercial-use-allowed", action="store_true")
    add.add_argument("--audio-cleared", action="store_true")
    add.add_argument("--graphics-cleared", action="store_true")
    add.add_argument("--attribution-required", action="store_true")
    add.add_argument(
        "--attribution-text",
        help="Exact credit line to publish when the permission requires attribution.",
    )

    bulk_add = subparsers.add_parser(
        "bulk-add",
        help="Add one permission grant per source account from a single documented agreement.",
    )
    bulk_add.add_argument(
        "--source-account",
        required=True,
        action="append",
        help="Source account covered by the agreement; repeat for multiple accounts.",
    )
    bulk_add.add_argument(
        "--source-platform", required=True, choices=[p.value for p in Platform]
    )
    bulk_add.add_argument(
        "--destination-platform",
        required=True,
        action="append",
        choices=[p.value for p in Platform],
    )
    bulk_add.add_argument("--licensor", required=True)
    bulk_add.add_argument("--evidence-reference", required=True)
    bulk_add.add_argument("--valid-from", required=True, help="ISO-8601 timestamp with timezone.")
    bulk_add.add_argument("--valid-until", required=True, help="ISO-8601 timestamp with timezone.")
    bulk_add.add_argument(
        "--territory",
        required=True,
        action="append",
        help="Covered territory; repeat for multiple values or pass 'worldwide'.",
    )
    bulk_add.add_argument("--derivative-edits-allowed", action="store_true")
    bulk_add.add_argument(
        "--watermark-removal-allowed",
        action="store_true",
        help=(
            "Record that the agreement explicitly permits removing or replacing "
            "the source creators' watermarks."
        ),
    )
    bulk_add.add_argument("--commercial-use-allowed", action="store_true")
    bulk_add.add_argument("--audio-cleared", action="store_true")
    bulk_add.add_argument("--graphics-cleared", action="store_true")
    bulk_add.add_argument("--attribution-required", action="store_true")
    bulk_add.add_argument(
        "--attribution-text",
        help="Exact credit line to publish when the permission requires attribution.",
    )

    revoke = subparsers.add_parser("revoke", help="Revoke a permission grant.")
    revoke.add_argument("grant_id")

    authorize_removal = subparsers.add_parser(
        "authorize-watermark-removal",
        help=(
            "Append explicit watermark-removal authorization to existing "
            "immutable grants whose cited evidence already covers it."
        ),
    )
    authorize_removal.add_argument("grant_id", nargs="+")
    authorize_removal.add_argument(
        "--confirm-existing-evidence-covers-watermark-removal",
        action="store_true",
        help=(
            "Required attestation that each cited agreement already permits "
            "removing or replacing the source creator's watermark."
        ),
    )

    listing = subparsers.add_parser("list", help="List permission records.")
    listing.add_argument("--active-only", action="store_true")

    subparsers.add_parser(
        "audit-unvalidated",
        help="List grants whose created_at is timezone-naive, i.e. written outside this CLI.",
    )
    subparsers.add_parser(
        "audit",
        help="Report unsanctioned timestamps and active placeholder evidence.",
    )
    args = parser.parse_args(argv)
    if (
        args.command == "authorize-watermark-removal"
        and not args.confirm_existing_evidence_covers_watermark_removal
    ):
        parser.error(
            "authorize-watermark-removal requires "
            "--confirm-existing-evidence-covers-watermark-removal"
        )
    return args


def build_grant(args: argparse.Namespace, source_account: str) -> RightsGrant:
    """Build one validated grant for a source account from the shared arguments."""

    grant = RightsGrant(
        source_account=source_account,
        source_platform=Platform(args.source_platform),
        destination_platforms=frozenset(
            Platform(item) for item in args.destination_platform
        ),
        licensor=args.licensor,
        evidence_reference=args.evidence_reference,
        valid_from=datetime.fromisoformat(args.valid_from),
        valid_until=datetime.fromisoformat(args.valid_until),
        territories=frozenset(args.territory),
        derivative_edits_allowed=args.derivative_edits_allowed,
        watermark_removal_allowed=args.watermark_removal_allowed,
        commercial_use_allowed=args.commercial_use_allowed,
        audio_cleared=args.audio_cleared,
        graphics_cleared=args.graphics_cleared,
        attribution_required=args.attribution_required,
        attribution_text=args.attribution_text,
    )
    if grant.has_placeholder_evidence:
        raise ValueError("permission grants require real licensor and evidence values")
    return grant


def build_bulk_grants(args: argparse.Namespace) -> list[RightsGrant]:
    """Validate every account of one agreement before a single row is written."""

    grants: dict[str, RightsGrant] = {}
    for account in args.source_account:
        grant = build_grant(args, account)
        grants[grant.source_account] = grant
    return list(grants.values())


def main() -> None:
    args = parse_args()
    ledger = RightsLedger(get_settings().rights_ledger_path)
    if args.command == "add":
        grant = ledger.add(build_grant(args, args.source_account))
        print(json.dumps(grant.model_dump(mode="json"), indent=2))
        return
    if args.command == "bulk-add":
        added = [ledger.add(grant) for grant in build_bulk_grants(args)]
        print(json.dumps([grant.model_dump(mode="json") for grant in added], indent=2))
        return
    if args.command == "revoke":
        grant = ledger.revoke(args.grant_id)
        print(json.dumps(grant.model_dump(mode="json"), indent=2))
        return
    if args.command == "authorize-watermark-removal":
        clarified = [
            ledger.add_watermark_removal_authorization(grant_id)
            for grant_id in args.grant_id
        ]
        print(
            json.dumps(
                [grant.model_dump(mode="json") for grant in clarified],
                indent=2,
            )
        )
        return
    if args.command == "audit-unvalidated":
        print(json.dumps(ledger.grants_with_naive_created_at(), indent=2))
        return
    if args.command == "audit":
        placeholders = ledger.active_grants_with_placeholder_evidence()
        print(
            json.dumps(
                {
                    "naive_created_at": ledger.grants_with_naive_created_at(),
                    "active_placeholder_evidence": [
                        {
                            "grant_id": grant.grant_id,
                            "source_account": grant.source_account,
                            "source_platform": grant.source_platform.value,
                        }
                        for grant in placeholders
                    ],
                },
                indent=2,
            )
        )
        return
    grants = ledger.list_grants(include_revoked=not args.active_only)
    print(json.dumps([grant.model_dump(mode="json") for grant in grants], indent=2))


if __name__ == "__main__":
    main()
