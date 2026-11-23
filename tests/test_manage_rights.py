"""CLI tests for the documented bulk-add path into the permission ledger."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

import manage_rights
from models import Platform
from services.rights_ledger import RightsLedger


def _bulk_arguments(*accounts: str, omit: str | None = None) -> list[str]:
    now = datetime.now(timezone.utc)
    arguments = [
        "bulk-add",
        "--source-platform",
        "youtube_shorts",
        "--destination-platform",
        "tiktok",
        "--licensor",
        "Authorized rights holder",
        "--evidence-reference",
        "contract-v1 stored in password manager",
        "--valid-from",
        (now - timedelta(days=1)).isoformat(),
        "--valid-until",
        (now + timedelta(days=30)).isoformat(),
        "--territory",
        "worldwide",
        "--derivative-edits-allowed",
        "--commercial-use-allowed",
        "--audio-cleared",
        "--graphics-cleared",
    ]
    for account in accounts:
        arguments.extend(["--source-account", account])
    if omit is not None:
        index = arguments.index(omit)
        del arguments[index : index + 2]
    return arguments


def test_bulk_add_creates_one_validated_grant_per_account(tmp_path) -> None:
    args = manage_rights.parse_args(_bulk_arguments("@example_creator_b", "example_creator_d"))
    ledger = RightsLedger(tmp_path / "rights.sqlite")

    for grant in manage_rights.build_bulk_grants(args):
        ledger.add(grant)

    assert {grant.source_account for grant in ledger.list_grants()} == {
        "example_creator_b",
        "example_creator_d",
    }
    for account in ("example_creator_b", "example_creator_d"):
        assert ledger.require_active_grant(
            source_account=account,
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            destination_territory="cyprus",
        ).licensor == "Authorized rights holder"


def test_bulk_add_deduplicates_the_same_account(tmp_path) -> None:
    args = manage_rights.parse_args(_bulk_arguments("@example_creator_b", "EXAMPLE_CREATOR_B"))

    grants = manage_rights.build_bulk_grants(args)

    assert [grant.source_account for grant in grants] == ["example_creator_b"]


@pytest.mark.parametrize(
    "omitted",
    ["--licensor", "--evidence-reference", "--territory", "--valid-until"],
)
def test_bulk_add_requires_explicit_permission_evidence(omitted: str) -> None:
    with pytest.raises(SystemExit):
        manage_rights.parse_args(_bulk_arguments("example_creator_b", omit=omitted))


def test_bulk_add_without_clearances_stays_inactive(tmp_path) -> None:
    arguments = [
        item
        for item in _bulk_arguments("example_creator_b")
        if item != "--audio-cleared"
    ]
    args = manage_rights.parse_args(arguments)
    ledger = RightsLedger(tmp_path / "rights.sqlite")

    for grant in manage_rights.build_bulk_grants(args):
        ledger.add(grant)

    with pytest.raises(PermissionError, match="no active permission"):
        ledger.require_active_grant(
            source_account="example_creator_b",
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            destination_territory="cyprus",
        )


def test_bulk_add_rejects_a_naive_validity_window() -> None:
    arguments = _bulk_arguments("example_creator_b")
    arguments[arguments.index("--valid-from") + 1] = "2026-07-19T00:00:00"
    args = manage_rights.parse_args(arguments)

    with pytest.raises(ValueError, match="timezone"):
        manage_rights.build_bulk_grants(args)


def test_bulk_add_records_the_attribution_condition() -> None:
    args = manage_rights.parse_args(
        [
            *_bulk_arguments("example_creator_b"),
            "--attribution-required",
            "--attribution-text",
            "Clip via @example_creator_b",
        ]
    )

    grants = manage_rights.build_bulk_grants(args)

    assert grants[0].attribution_required is True
    assert grants[0].attribution_text == "Clip via @example_creator_b"


def test_add_records_the_attribution_condition() -> None:
    arguments = _bulk_arguments("example_creator_b")
    arguments[0] = "add"
    args = manage_rights.parse_args(
        [*arguments, "--attribution-required", "--attribution-text", "Clip via @example_creator_d"]
    )

    grant = manage_rights.build_grant(args, args.source_account)

    assert grant.attribution_required is True
    assert grant.attribution_text == "Clip via @example_creator_d"


def test_grants_added_without_the_flags_carry_no_attribution() -> None:
    args = manage_rights.parse_args(_bulk_arguments("example_creator_b"))

    grants = manage_rights.build_bulk_grants(args)

    assert grants[0].attribution_required is False
    assert grants[0].attribution_text is None


def test_watermark_removal_permission_is_separate_and_explicit() -> None:
    ordinary = manage_rights.build_bulk_grants(
        manage_rights.parse_args(_bulk_arguments("example_creator_b"))
    )[0]
    permitted = manage_rights.build_bulk_grants(
        manage_rights.parse_args(
            [*_bulk_arguments("example_creator_b"), "--watermark-removal-allowed"]
        )
    )[0]

    assert ordinary.watermark_removal_allowed is False
    assert permitted.watermark_removal_allowed is True


def test_existing_grant_clarification_requires_an_explicit_attestation() -> None:
    grant_id = "0123456789abcdef"

    with pytest.raises(SystemExit):
        manage_rights.parse_args(["authorize-watermark-removal", grant_id])

    args = manage_rights.parse_args(
        [
            "authorize-watermark-removal",
            grant_id,
            "--confirm-existing-evidence-covers-watermark-removal",
        ]
    )

    assert args.grant_id == [grant_id]
    assert args.confirm_existing_evidence_covers_watermark_removal is True


def test_audit_subcommand_takes_no_arguments() -> None:
    assert manage_rights.parse_args(["audit-unvalidated"]).command == "audit-unvalidated"
    assert manage_rights.parse_args(["audit"]).command == "audit"


@pytest.mark.parametrize("field", ["--licensor", "--evidence-reference"])
def test_add_rejects_placeholder_permission_evidence(field: str) -> None:
    arguments = _bulk_arguments("example_creator_b")
    arguments[arguments.index(field) + 1] = "FILL IN"
    args = manage_rights.parse_args(arguments)

    with pytest.raises(ValueError, match="real licensor and evidence"):
        manage_rights.build_bulk_grants(args)
