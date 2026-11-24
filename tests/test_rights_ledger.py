"""Permission ledger tests for live-publication hard gates."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from models import Platform
from services.rights_ledger import RightsGrant, RightsLedger


def _grant(**updates: object) -> RightsGrant:
    now = datetime.now(timezone.utc)
    values: dict[str, object] = {
        "source_account": "@example_creator_b",
        "source_platform": Platform.YOUTUBE_SHORTS,
        "destination_platforms": frozenset({Platform.TIKTOK}),
        "licensor": "Authorized rights holder",
        "evidence_reference": "contract-v1 stored in password manager",
        "valid_from": now - timedelta(days=1),
        "valid_until": now + timedelta(days=30),
        "territories": frozenset({"worldwide"}),
        "derivative_edits_allowed": True,
        "commercial_use_allowed": True,
        "audio_cleared": True,
        "graphics_cleared": True,
    }
    values.update(updates)
    return RightsGrant(**values)


def test_active_grant_is_normalized_and_found(tmp_path) -> None:
    ledger = RightsLedger(tmp_path / "private" / "rights.sqlite")
    grant = ledger.add(_grant())

    found = ledger.require_active_grant(
        source_account="EXAMPLE_CREATOR_B",
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        destination_territory="Cyprus",
    )

    assert found.grant_id == grant.grant_id
    assert ledger.path.stat().st_mode & 0o777 == 0o600
    assert ledger.path.parent.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize(
    "updates",
    [
        {"derivative_edits_allowed": False},
        {"commercial_use_allowed": False},
        {"audio_cleared": False},
        {"graphics_cleared": False},
        {"valid_until": datetime.now(timezone.utc) - timedelta(seconds=1)},
    ],
)
def test_incomplete_or_expired_grant_fails_closed(tmp_path, updates) -> None:
    if "valid_until" in updates:
        updates["valid_from"] = updates["valid_until"] - timedelta(days=1)
    ledger = RightsLedger(tmp_path / "rights.sqlite")
    ledger.add(_grant(**updates))

    with pytest.raises(PermissionError, match="no active permission"):
        ledger.require_active_grant(
            source_account="example_creator_b",
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            destination_territory="cyprus",
        )


@pytest.mark.parametrize("field", ["licensor", "evidence_reference"])
def test_placeholder_evidence_never_authorizes_publication(tmp_path, field) -> None:
    ledger = RightsLedger(tmp_path / "rights.sqlite")
    grant = ledger.add(_grant(**{field: "FILL IN"}))

    assert grant.has_placeholder_evidence is True
    assert ledger.active_grant_for(
        source_account="example_creator_b",
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        destination_territory="cyprus",
    ) is None
    assert [item.grant_id for item in ledger.active_grants_with_placeholder_evidence()] == [
        grant.grant_id
    ]


def test_revocation_is_auditable_and_blocks_use(tmp_path) -> None:
    ledger = RightsLedger(tmp_path / "rights.sqlite")
    grant = ledger.add(_grant())
    revoked = ledger.revoke(grant.grant_id)

    assert revoked.revoked_at is not None
    assert ledger.list_grants()[0].revoked_at is not None
    with pytest.raises(PermissionError):
        ledger.require_active_grant(
            source_account="example_creator_b",
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            destination_territory="cyprus",
        )


def test_wrong_route_is_not_covered(tmp_path) -> None:
    ledger = RightsLedger(tmp_path / "rights.sqlite")
    ledger.add(_grant())

    assert not ledger.has_any_active_route_grant(
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        destination_territory="cyprus",
    )


def test_specific_territory_does_not_cover_another_territory(tmp_path) -> None:
    ledger = RightsLedger(tmp_path / "rights.sqlite")
    ledger.add(_grant(territories=frozenset({"Cyprus"})))

    assert ledger.active_grant_for(
        source_account="example_creator_b",
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        destination_territory=" cyprus ",
    ) is not None
    with pytest.raises(PermissionError, match="destination territory"):
        ledger.require_active_grant(
            source_account="example_creator_b",
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            destination_territory="spain",
        )


def test_destination_territory_must_be_nonempty(tmp_path) -> None:
    ledger = RightsLedger(tmp_path / "rights.sqlite")
    ledger.add(_grant())

    with pytest.raises(ValueError, match="territory must be explicit"):
        ledger.require_active_grant(
            source_account="example_creator_b",
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            destination_territory="  ",
        )


def test_grant_territories_must_be_explicit() -> None:
    values = _grant().model_dump()
    values.pop("territories")

    with pytest.raises(ValueError):
        RightsGrant(**values)


def test_attribution_condition_round_trips_through_the_ledger(tmp_path) -> None:
    ledger = RightsLedger(tmp_path / "rights.sqlite")
    ledger.add(
        _grant(attribution_required=True, attribution_text="Clip via @example_creator_b")
    )

    stored = ledger.require_active_grant(
        source_account="example_creator_b",
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        destination_territory="cyprus",
    )

    assert stored.attribution_required is True
    assert stored.attribution_text == "Clip via @example_creator_b"


def test_grants_default_to_no_attribution_condition() -> None:
    grant = _grant()

    assert grant.attribution_required is False
    assert grant.attribution_text is None


def test_grants_default_to_no_watermark_removal_permission() -> None:
    grant = _grant()

    assert grant.watermark_removal_allowed is False


def test_watermark_removal_requires_its_own_explicit_permission(tmp_path) -> None:
    ledger = RightsLedger(tmp_path / "rights.sqlite")
    ledger.add(_grant())

    ordinary = ledger.active_grant_for(
        source_account="example_creator_b",
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        destination_territory="cyprus",
    )
    removal = ledger.active_grant_for(
        source_account="example_creator_b",
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        destination_territory="cyprus",
        watermark_removal_required=True,
    )

    assert ordinary is not None
    assert removal is None

    ledger.add(_grant(watermark_removal_allowed=True))
    assert ledger.active_grant_for(
        source_account="example_creator_b",
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        destination_territory="cyprus",
        watermark_removal_required=True,
    ) is not None


def test_existing_evidence_can_be_clarified_without_rewriting_the_grant(tmp_path) -> None:
    ledger = RightsLedger(tmp_path / "rights.sqlite")
    original = ledger.add(_grant())

    clarified = ledger.add_watermark_removal_authorization(original.grant_id)
    repeated = ledger.add_watermark_removal_authorization(original.grant_id)
    records = {grant.grant_id: grant for grant in ledger.list_grants()}

    assert clarified.grant_id != original.grant_id
    assert clarified.supplements_grant_id == original.grant_id
    assert clarified.watermark_removal_allowed is True
    assert repeated.grant_id == clarified.grant_id
    assert len(records) == 2
    assert records[original.grant_id].watermark_removal_allowed is False
    assert records[original.grant_id].supplements_grant_id is None


def test_revoked_grant_cannot_gain_a_watermark_removal_clarification(tmp_path) -> None:
    ledger = RightsLedger(tmp_path / "rights.sqlite")
    original = ledger.add(_grant())
    ledger.revoke(original.grant_id)

    with pytest.raises(PermissionError, match="revoked"):
        ledger.add_watermark_removal_authorization(original.grant_id)


@pytest.mark.parametrize(
    "updates",
    [
        {"attribution_required": True},
        {"attribution_required": True, "attribution_text": "   "},
        {"attribution_text": "Clip via @example_creator_b"},
    ],
)
def test_attribution_condition_and_credit_line_cannot_be_separated(updates) -> None:
    with pytest.raises(ValueError, match="attribution"):
        _grant(**updates)


def test_grants_stored_before_attribution_existed_still_load() -> None:
    payload = _grant().model_dump(mode="json")
    payload.pop("attribution_required")
    payload.pop("attribution_text")

    restored = RightsGrant.model_validate_json(json.dumps(payload))

    assert restored.attribution_required is False
    assert restored.attribution_text is None


def test_grants_stored_before_watermark_permission_existed_fail_closed() -> None:
    payload = _grant(watermark_removal_allowed=True).model_dump(mode="json")
    payload.pop("watermark_removal_allowed")

    restored = RightsGrant.model_validate_json(json.dumps(payload))

    assert restored.watermark_removal_allowed is False
    assert restored.supplements_grant_id is None


def test_ledger_uses_dedicated_leaf_without_chmodding_configured_parent(tmp_path) -> None:
    configured_parent = tmp_path / "shared-runs"
    configured_parent.mkdir(mode=0o755)
    configured_parent.chmod(0o755)

    ledger = RightsLedger(configured_parent / "rights.sqlite")

    assert configured_parent.stat().st_mode & 0o777 == 0o755
    assert ledger.path.parent != configured_parent
    assert ledger.path.parent.stat().st_mode & 0o777 == 0o700
    assert (ledger.path.parent / ".app-storage").is_file()


def test_symlink_path_is_rejected(tmp_path) -> None:
    target = tmp_path / "target.sqlite"
    target.touch()
    link = tmp_path / "rights.sqlite"
    link.symlink_to(target)

    with pytest.raises(ValueError, match="symlink"):
        RightsLedger(link)


def test_symlinked_sqlite_sidecar_is_rejected_before_connection(tmp_path) -> None:
    ledger = RightsLedger(tmp_path / "rights.sqlite")
    sidecar = ledger.path.with_name(f"{ledger.path.name}-wal")
    sidecar.symlink_to(tmp_path / "outside-wal")

    with pytest.raises(ValueError, match="symlink"):
        ledger.list_grants()


def test_naive_created_at_rows_are_reported_for_deliberate_re_issue(tmp_path) -> None:
    ledger = RightsLedger(tmp_path / "rights.sqlite")
    validated = ledger.add(_grant())
    raw = _grant(source_account="rawwriter")
    connection = sqlite3.connect(ledger.path)
    connection.execute(
        """
        INSERT INTO rights_grants (
            grant_id, source_account, source_platform, grant_json,
            valid_from, valid_until, revoked_at, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?)
        """,
        (
            raw.grant_id,
            raw.source_account,
            raw.source_platform.value,
            raw.model_dump_json(),
            raw.valid_from.isoformat(),
            raw.valid_until.isoformat(),
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        ),
    )
    connection.commit()
    connection.close()

    reported = ledger.grants_with_naive_created_at()

    assert [row["grant_id"] for row in reported] == [raw.grant_id]
    assert validated.grant_id not in {row["grant_id"] for row in reported}
    assert reported[0]["source_account"] == "rawwriter"


def _noncommercial_lookup(ledger: RightsLedger) -> RightsGrant | None:
    return ledger.active_grant_for(
        source_account="example_creator_b",
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        destination_territory="Cyprus",
    )


def test_noncommercial_grant_fails_closed_by_default(tmp_path) -> None:
    ledger = RightsLedger(tmp_path / "rights.sqlite")
    ledger.add(_grant(commercial_use_allowed=False))

    assert _noncommercial_lookup(ledger) is None


def test_noncommercial_grant_covers_an_unmonetized_channel(tmp_path) -> None:
    ledger = RightsLedger(tmp_path / "rights.sqlite", require_commercial_use=False)
    grant = ledger.add(_grant(commercial_use_allowed=False))

    found = _noncommercial_lookup(ledger)

    assert found is not None and found.grant_id == grant.grant_id
    assert ledger.has_any_active_route_grant(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        destination_territory="Cyprus",
    )


@pytest.mark.parametrize(
    "updates",
    [
        {"derivative_edits_allowed": False},
        {"audio_cleared": False},
        {"graphics_cleared": False},
    ],
)
def test_noncommercial_mode_keeps_every_other_requirement(tmp_path, updates) -> None:
    ledger = RightsLedger(tmp_path / "rights.sqlite", require_commercial_use=False)
    ledger.add(_grant(commercial_use_allowed=False, **updates))

    with pytest.raises(PermissionError, match="no active permission"):
        ledger.require_active_grant(
            source_account="example_creator_b",
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            destination_territory="Cyprus",
        )


def test_settings_only_drop_commercial_requirement_when_unmonetized(tmp_path) -> None:
    from config import Settings

    path = tmp_path / "rights.sqlite"
    default = Settings(_env_file=None, rights_ledger_path=path)
    unmonetized = Settings(
        _env_file=None,
        rights_ledger_path=path,
        channel_monetized=False,
        source_noncommercial_grants_allowed=True,
    )

    assert default.rights_require_commercial_use is True
    assert RightsLedger.from_settings(default).require_commercial_use is True
    assert unmonetized.rights_require_commercial_use is False
    assert RightsLedger.from_settings(unmonetized).require_commercial_use is False


def test_settings_refuse_noncommercial_grants_on_a_monetized_channel() -> None:
    from config import Settings

    with pytest.raises(ValueError, match="requires CHANNEL_MONETIZED=false"):
        Settings(_env_file=None, source_noncommercial_grants_allowed=True)
