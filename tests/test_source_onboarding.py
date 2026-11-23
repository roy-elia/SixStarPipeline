"""Creator source bundles bind rights and fixture bytes before activation."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

import pytest

from services.source_onboarding import SourceOnboardingBundle, validate_source_bundle


def _bundle(digest: str) -> SourceOnboardingBundle:
    now = datetime(2026, 9, 11, tzinfo=timezone.utc)
    return SourceOnboardingBundle(
        source_account="@creator",
        source_platform="tiktok",
        destination_platforms=["youtube_shorts"],
        licensor="Creator Media LLC",
        evidence_reference="signed-agreement-2026-09-11",
        valid_from=now,
        valid_until=now + timedelta(days=365),
        territories=["worldwide"],
        derivative_edits_allowed=True,
        watermark_removal_allowed=False,
        commercial_use_allowed=True,
        audio_cleared=True,
        graphics_cleared=True,
        attribution_required=True,
        attribution_text="Clip via @creator",
        fixtures=[
            {"path": "fixtures/clean.mp4", "sha256": digest, "canary_role": "clean"}
        ],
    )


def test_valid_bundle_is_ready_without_mutating_state(tmp_path) -> None:
    fixture = tmp_path / "fixtures" / "clean.mp4"
    fixture.parent.mkdir()
    fixture.write_bytes(b"licensed fixture")
    digest = hashlib.sha256(fixture.read_bytes()).hexdigest()

    result = validate_source_bundle(_bundle(digest), bundle_dir=tmp_path)

    assert result["ready"] is True
    assert result["source_account"] == "creator"
    assert result["routes"] == ["tiktok_to_youtube"]


def test_fixture_checksum_mismatch_is_rejected(tmp_path) -> None:
    fixture = tmp_path / "fixtures" / "clean.mp4"
    fixture.parent.mkdir()
    fixture.write_bytes(b"changed fixture")

    with pytest.raises(ValueError, match="checksum mismatch"):
        validate_source_bundle(_bundle("0" * 64), bundle_dir=tmp_path)


def test_symlinked_fixture_is_rejected(tmp_path) -> None:
    target = tmp_path / "licensed.mp4"
    target.write_bytes(b"licensed fixture")
    fixture = tmp_path / "fixtures" / "clean.mp4"
    fixture.parent.mkdir()
    fixture.symlink_to(target)
    digest = hashlib.sha256(target.read_bytes()).hexdigest()

    with pytest.raises(ValueError, match="symlink"):
        validate_source_bundle(_bundle(digest), bundle_dir=tmp_path)
