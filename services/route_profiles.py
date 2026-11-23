"""Small typed operator profiles compiled into the larger Settings surface."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Literal

from pydantic import Field

from config import Settings, unknown_env_file_keys
from models import StrictSchema


class RouteProfile(StrictSchema):
    profile_name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,63}$")
    route: Literal["tiktok_to_youtube", "youtube_to_tiktok"]
    scheduler_runs_per_day: int = Field(ge=1, le=2)
    youtube_posts_per_day: int = Field(ge=0, le=20)
    original_analysis_per_week: int = Field(default=1, ge=0, le=7)
    candidate_queue_target_depth: int = Field(default=2, ge=0, le=20)
    require_human_approval: Literal[True] = True
    allow_public_posts: bool = False

    def settings_overrides(self) -> dict[str, object]:
        """Compile only reviewed, non-secret operational controls."""

        return {
            "scheduler_runs_per_day": self.scheduler_runs_per_day,
            "weekly_digest_youtube_daily_target": self.youtube_posts_per_day,
            "candidate_queue_target_depth": self.candidate_queue_target_depth,
            "allow_public_posts": self.allow_public_posts,
        }


def load_route_profile(path: Path) -> RouteProfile:
    requested = path.expanduser()
    if requested.is_symlink() or not requested.is_file():
        raise ValueError("route profile must be a regular file")
    return RouteProfile.model_validate_json(requested.read_text(encoding="utf-8"))


def effective_route_profile(profile: RouteProfile, settings: Settings) -> dict[str, object]:
    overrides = profile.settings_overrides()
    effective = settings.model_copy(update=overrides)
    return {
        "profile": profile.model_dump(mode="json"),
        "compiled_settings": {
            name: getattr(effective, name) for name in sorted(overrides)
        },
        "safety_gates": {
            "human_approval_required": True,
            "rights_grant_required": True,
            "derived_metrics_compliance_accepted": (
                effective.youtube_derived_metrics_compliance_accepted
            ),
        },
    }


def audit_configuration(
    profile: RouteProfile,
    *,
    settings: Settings,
    env_path: Path,
    project_root: Path,
) -> dict[str, object]:
    """Report unknown, deprecated, redundant, and apparently unused controls."""

    deprecated = {
        "YOUTUBE_DAILY_POST_GOAL": "WEEKLY_DIGEST_YOUTUBE_DAILY_TARGET",
        "CLAUDE_REVIEW_BRANCH": "main",
    }
    env_keys = _env_keys(env_path)
    defaults = Settings(_env_file=None)
    overrides = profile.settings_overrides()
    redundant = sorted(
        key for key, value in overrides.items() if getattr(defaults, key) == value
    )
    return {
        "unknown_env_keys": list(unknown_env_file_keys(env_path)),
        "deprecated_env_keys": {
            key: replacement for key, replacement in deprecated.items() if key in env_keys
        },
        "redundant_profile_fields": redundant,
        "apparently_unused_settings": _apparently_unused_settings(project_root),
        "settings_total": len(Settings.model_fields),
        "profile_controlled_settings": sorted(overrides),
    }


def _env_keys(path: Path) -> set[str]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return set()
    return {
        match.group(1)
        for line in lines
        if (match := re.match(r"^\s*(?:export\s+)?([A-Z][A-Z0-9_]*)\s*=", line))
    }


def _apparently_unused_settings(project_root: Path) -> list[str]:
    """Conservative text audit; results are candidates, never automatic deletions."""

    sources: list[str] = []
    for path in project_root.rglob("*.py"):
        relative = path.relative_to(project_root)
        if any(part in {".git", ".venv", ".claude"} for part in relative.parts):
            continue
        if path.name == "config.py":
            continue
        try:
            sources.append(path.read_text(encoding="utf-8"))
        except OSError:
            continue
    corpus = "\n".join(sources)
    return sorted(
        name
        for name in Settings.model_fields
        if f".{name}" not in corpus and f'"{name}"' not in corpus and f"'{name}'" not in corpus
    )


def write_profile(path: Path, profile: RouteProfile) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(profile.model_dump(mode="json"), indent=2) + "\n", encoding="utf-8")


__all__ = [
    "RouteProfile",
    "audit_configuration",
    "effective_route_profile",
    "load_route_profile",
]
