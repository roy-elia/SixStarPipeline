"""Validate a creator-supplied source onboarding bundle before activation."""

from __future__ import annotations

import hashlib
from datetime import datetime
from pathlib import Path

from pydantic import Field, model_validator

from models import Platform, StrictSchema
from services.rights_ledger import RightsGrant
from services.source_registry import SourceRegistry


class SourceFixture(StrictSchema):
    path: str = Field(..., min_length=1, max_length=500)
    sha256: str = Field(..., pattern=r"^[a-f0-9]{64}$")
    canary_role: str = Field(..., min_length=1, max_length=80)


class SourceOnboardingBundle(StrictSchema):
    source_account: str = Field(..., min_length=1, max_length=200)
    source_platform: Platform
    destination_platforms: list[Platform] = Field(..., min_length=1, max_length=2)
    licensor: str = Field(..., min_length=2, max_length=300)
    evidence_reference: str = Field(..., min_length=4, max_length=500)
    valid_from: datetime
    valid_until: datetime
    territories: list[str] = Field(..., min_length=1, max_length=50)
    derivative_edits_allowed: bool
    watermark_removal_allowed: bool
    commercial_use_allowed: bool
    audio_cleared: bool
    graphics_cleared: bool
    attribution_required: bool = False
    attribution_text: str | None = Field(default=None, max_length=200)
    fixtures: list[SourceFixture] = Field(..., min_length=1, max_length=20)

    @model_validator(mode="after")
    def validate_route_and_rights(self) -> "SourceOnboardingBundle":
        if self.source_platform in self.destination_platforms:
            raise ValueError("source and destination platforms must differ")
        if len(set(self.destination_platforms)) != len(self.destination_platforms):
            raise ValueError("destination platforms must be unique")
        if not self.derivative_edits_allowed:
            raise ValueError("the pipeline requires derivative-edit permission")
        if self.attribution_required and not self.attribution_text:
            raise ValueError("required attribution needs exact attribution text")
        if not self.attribution_required and self.attribution_text:
            raise ValueError("attribution text requires attribution_required=true")
        return self

    def rights_grant(self) -> RightsGrant:
        return RightsGrant(
            source_account=self.source_account,
            source_platform=self.source_platform,
            destination_platforms=frozenset(self.destination_platforms),
            licensor=self.licensor,
            evidence_reference=self.evidence_reference,
            valid_from=self.valid_from,
            valid_until=self.valid_until,
            territories=frozenset(self.territories),
            derivative_edits_allowed=self.derivative_edits_allowed,
            watermark_removal_allowed=self.watermark_removal_allowed,
            commercial_use_allowed=self.commercial_use_allowed,
            audio_cleared=self.audio_cleared,
            graphics_cleared=self.graphics_cleared,
            attribution_required=self.attribution_required,
            attribution_text=self.attribution_text,
        )


def validate_source_bundle(
    bundle: SourceOnboardingBundle,
    *,
    bundle_dir: Path,
) -> dict[str, object]:
    """Validate rights semantics and every fixture byte without changing state."""

    grant = bundle.rights_grant()
    if grant.has_placeholder_evidence:
        raise ValueError("source bundle requires real licensor and evidence values")
    root = bundle_dir.expanduser().resolve()
    fixture_results = []
    for fixture in bundle.fixtures:
        relative = Path(fixture.path)
        if relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts):
            raise ValueError("source fixture path must be relative and normalized")
        unresolved = root / relative
        bundle_paths = (
            root.joinpath(*relative.parts[:index])
            for index in range(1, len(relative.parts) + 1)
        )
        if any(path.is_symlink() for path in bundle_paths):
            raise ValueError("source fixture must not traverse a symlink")
        candidate = unresolved.resolve()
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise ValueError("source fixture escaped the bundle directory") from exc
        if not candidate.is_file():
            raise ValueError("source fixture must be a regular non-symlink file")
        observed = _sha256(candidate)
        if observed != fixture.sha256:
            raise ValueError(f"source fixture checksum mismatch: {fixture.path}")
        fixture_results.append(
            {
                "path": fixture.path,
                "sha256": observed,
                "canary_role": fixture.canary_role,
            }
        )
    return {
        "ready": True,
        "source_account": SourceRegistry.normalize_account(bundle.source_account),
        "routes": [
            f"{_route_name(bundle.source_platform)}_to_{_route_name(destination)}"
            for destination in bundle.destination_platforms
        ],
        "grant": grant.model_dump(mode="json"),
        "fixtures": fixture_results,
        "follow_up": [
            "add the validated grant with manage_rights.py",
            "add the account to APPROVED_SOURCE_ACCOUNTS",
            "register the source with manage_sources.py",
            "install and pass the private watermark canary when cleanup is allowed",
            "run a private end-to-end canary before public scheduling",
        ],
    }


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _route_name(platform: Platform) -> str:
    return "youtube" if platform == Platform.YOUTUBE_SHORTS else platform.value


__all__ = ["SourceFixture", "SourceOnboardingBundle", "validate_source_bundle"]
