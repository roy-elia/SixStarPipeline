"""Operator workflow for briefs, recordings, manifests, and private canaries."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator, model_validator

from models import StrictSchema
from services.original_analysis import AnalysisSegment, OriginalAnalysisManifest


VOICE_SUFFIXES = frozenset({".aac", ".m4a", ".mp3", ".wav"})
CANARY_LOG = ".canary-events.jsonl"


class EpisodeBriefSegment(StrictSchema):
    role: Literal["hook", "context", "evidence", "conclusion"]
    duration_seconds: float = Field(gt=0, le=45)
    heading: str = Field(min_length=1, max_length=60)
    narration: str = Field(min_length=1, max_length=280)
    visual_filename: str = Field(min_length=1, max_length=120)


class EpisodeBrief(StrictSchema):
    episode_id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{2,63}$")
    title: str = Field(min_length=1, max_length=100)
    series: str = Field(min_length=1, max_length=80)
    fact_check_references: list[str] = Field(min_length=1, max_length=20)
    segments: list[EpisodeBriefSegment] = Field(min_length=4, max_length=4)

    @field_validator("fact_check_references")
    @classmethod
    def references_are_not_placeholders(cls, values: list[str]) -> list[str]:
        if any(not value.strip() or "todo" in value.casefold() for value in values):
            raise ValueError("fact-check references must be completed")
        return values

    @model_validator(mode="after")
    def structure_is_renderable(self) -> "EpisodeBrief":
        if [segment.role for segment in self.segments] != [
            "hook",
            "context",
            "evidence",
            "conclusion",
        ]:
            raise ValueError("brief segments must be hook, context, evidence, conclusion")
        duration = sum(segment.duration_seconds for segment in self.segments)
        if not 60 <= duration <= 90:
            raise ValueError("brief duration must total 60 to 90 seconds")
        if self.segments[0].duration_seconds > 2:
            raise ValueError("brief hook must finish within two seconds")
        return self


def initialize_episode_workspace(root: Path, *, episode_id: str) -> dict[str, str]:
    """Create a safe, human-editable episode kit without generating a voice."""

    if re.fullmatch(r"[a-z0-9][a-z0-9-]{2,63}", episode_id) is None:
        raise ValueError("episode id must use lowercase letters, numbers, and hyphens")
    workspace = root.expanduser() / episode_id
    if workspace.exists():
        raise FileExistsError("episode workspace already exists")
    recordings = workspace / "recordings"
    diagrams = workspace / "diagrams"
    recordings.mkdir(parents=True)
    diagrams.mkdir()
    segments = [
        ("hook", 2, "Opening claim"),
        ("context", 18, "Match context"),
        ("evidence", 28, "Evidence"),
        ("conclusion", 17, "Conclusion"),
    ]
    brief = {
        "episode_id": episode_id,
        "title": "Replace with a specific analysis title",
        "series": "Alcaraz analysis",
        "fact_check_references": ["TODO: add a specific source reference"],
        "segments": [],
    }
    for role, duration, heading in segments:
        filename = f"{role}.svg"
        (diagrams / filename).write_text(_diagram_svg(heading), encoding="utf-8")
        brief["segments"].append(
            {
                "role": role,
                "duration_seconds": duration,
                "heading": heading,
                "narration": f"Replace with operator-written {role} narration.",
                "visual_filename": filename,
            }
        )
    brief_path = workspace / "episode-brief.json"
    brief_path.write_text(json.dumps(brief, indent=2) + "\n", encoding="utf-8")
    (recordings / "DROP-ONE-RECORDING-HERE.txt").write_text(
        "Add exactly one operator-recorded .aac, .m4a, .mp3, or .wav file here.\n",
        encoding="utf-8",
    )
    return {"workspace": str(workspace), "brief": str(brief_path)}


def assemble_episode_manifest(workspace: Path) -> Path:
    """Turn a completed brief and one human recording into a strict manifest."""

    root = workspace.expanduser().resolve(strict=True)
    brief = EpisodeBrief.model_validate_json(
        (root / "episode-brief.json").read_text(encoding="utf-8")
    )
    recordings = [
        path
        for path in (root / "recordings").iterdir()
        if path.is_file() and not path.is_symlink() and path.suffix.casefold() in VOICE_SUFFIXES
    ]
    if len(recordings) != 1:
        raise ValueError("episode workspace must contain exactly one operator recording")
    voice = recordings[0]
    segments: list[AnalysisSegment] = []
    for item in brief.segments:
        visual = root / "diagrams" / item.visual_filename
        if visual.is_symlink() or not visual.is_file():
            raise ValueError(f"brief visual is missing or unsafe: {item.visual_filename}")
        segments.append(
            AnalysisSegment(
                role=item.role,
                duration_seconds=item.duration_seconds,
                heading=item.heading,
                narration=item.narration,
                visual_path=str(visual.relative_to(root)),
                visual_kind="original_diagram",
                visual_sha256=_sha256(visual),
            )
        )
    manifest = OriginalAnalysisManifest(
        episode_id=brief.episode_id,
        title=brief.title,
        duration_seconds=sum(item.duration_seconds for item in brief.segments),
        series=brief.series,
        voice_path=str(voice.relative_to(root)),
        voice_sha256=_sha256(voice),
        fact_check_references=brief.fact_check_references,
        segments=segments,
    )
    manifest_path = root / "manifest.json"
    manifest_path.write_text(manifest.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return manifest_path


def record_private_canary(
    workspace: Path,
    *,
    rendered_video: Path,
    visibility: Literal["private", "unlisted"],
    platform_reference: str,
    now: datetime | None = None,
) -> dict[str, object]:
    """Record a non-public canary. This cannot publish or approve anything."""

    video = rendered_video.expanduser().resolve(strict=True)
    event = {
        "event": "canary_recorded",
        "visibility": visibility,
        "platform_reference": platform_reference.strip(),
        "video_sha256": _sha256(video),
        "recorded_at": _aware(now).isoformat(),
    }
    if not event["platform_reference"]:
        raise ValueError("canary platform reference is required")
    existing = next(
        (
            item
            for item in reversed(_read_events(workspace))
            if item.get("event") == "canary_recorded"
            and item.get("video_sha256") == event["video_sha256"]
            and item.get("platform_reference") == event["platform_reference"]
        ),
        None,
    )
    if existing is not None:
        return existing
    _append_event(workspace, event)
    return event


def approve_private_canary(
    workspace: Path,
    *,
    reviewed_by: str,
    notes: str,
    now: datetime | None = None,
) -> dict[str, object]:
    """Record explicit human approval after a private or unlisted review."""

    status = private_canary_status(workspace)
    if status["latest_canary"] is None:
        raise ValueError("a private or unlisted canary must be recorded first")
    if not reviewed_by.strip() or not notes.strip():
        raise ValueError("reviewer and review notes are required")
    event = {
        "event": "canary_approved",
        "reviewed_by": reviewed_by.strip(),
        "notes": notes.strip(),
        "approved_at": _aware(now).isoformat(),
        "video_sha256": status["latest_canary"]["video_sha256"],
    }
    _append_event(workspace, event)
    return event


def private_canary_status(workspace: Path) -> dict[str, object]:
    events = _read_events(workspace)
    latest = next((item for item in reversed(events) if item.get("event") == "canary_recorded"), None)
    approved = next(
        (
            item
            for item in reversed(events)
            if item.get("event") == "canary_approved"
            and latest is not None
            and item.get("video_sha256") == latest.get("video_sha256")
        ),
        None,
    )
    return {"latest_canary": latest, "approved": approved is not None, "approval": approved}


def canary_program_status(
    root: Path,
    *,
    target: int = 10,
    now: datetime | None = None,
) -> dict[str, object]:
    """Aggregate private canary progress without treating approval as publication."""

    if target < 1:
        raise ValueError("canary target must be positive")
    instant = _aware(now)
    week_start = (instant - timedelta(days=instant.weekday())).date()
    workspaces: list[Path] = []
    expanded = root.expanduser()
    try:
        workspaces = [
            path
            for path in expanded.iterdir()
            if path.is_dir() and not path.is_symlink()
        ]
    except FileNotFoundError:
        pass
    recorded_hashes: set[str] = set()
    approved_hashes: set[str] = set()
    approved_this_week: set[str] = set()
    awaiting_review = 0
    for workspace in workspaces:
        events = _read_events(workspace)
        recorded = {
            str(item["video_sha256"])
            for item in events
            if item.get("event") == "canary_recorded"
            and isinstance(item.get("video_sha256"), str)
        }
        approvals = {
            str(item["video_sha256"]): item
            for item in events
            if item.get("event") == "canary_approved"
            and isinstance(item.get("video_sha256"), str)
        }
        recorded_hashes.update(recorded)
        approved_hashes.update(recorded & approvals.keys())
        awaiting_review += len(recorded - approvals.keys())
        for digest, event in approvals.items():
            approved_at = event.get("approved_at")
            try:
                approved_date = datetime.fromisoformat(str(approved_at)).date()
            except ValueError:
                continue
            if digest in recorded and week_start <= approved_date <= instant.date():
                approved_this_week.add(digest)
    approved_count = len(approved_hashes)
    return {
        "target": target,
        "recorded": len(recorded_hashes),
        "approved": approved_count,
        "remaining": max(0, target - approved_count),
        "approved_this_week": len(approved_this_week),
        "awaiting_review": awaiting_review,
        "complete": approved_count >= target,
        "next_action": (
            "rollout_review"
            if approved_count >= target
            else "review_private_canary"
            if awaiting_review
            else "prepare_next_episode"
        ),
    }


def _append_event(workspace: Path, event: dict[str, object]) -> None:
    path = workspace.expanduser().resolve(strict=True) / CANARY_LOG
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, sort_keys=True) + "\n")
    path.chmod(0o600)


def _read_events(workspace: Path) -> list[dict[str, object]]:
    path = workspace.expanduser().resolve(strict=True) / CANARY_LOG
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    return [payload for line in lines if isinstance((payload := json.loads(line)), dict)]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _aware(value: datetime | None) -> datetime:
    instant = value or datetime.now(timezone.utc)
    if instant.tzinfo is None:
        raise ValueError("workflow timestamps must include a timezone")
    return instant.astimezone(timezone.utc)


def _diagram_svg(heading: str) -> str:
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" width="1080" height="1920" '
        'viewBox="0 0 1080 1920">\n'
        '<rect width="1080" height="1920" fill="#07111f"/>\n'
        '<rect x="90" y="310" width="900" height="1100" rx="36" '
        'fill="#10233c" stroke="#6ee7b7" stroke-width="8"/>\n'
        f'<text x="540" y="250" text-anchor="middle" fill="#ffffff" '
        f'font-family="Arial" font-size="64">{heading}</text>\n'
        '<text x="540" y="860" text-anchor="middle" fill="#9ca3af" '
        'font-family="Arial" font-size="42">Replace this template with an original diagram</text>\n'
        '</svg>\n'
    )


__all__ = [
    "EpisodeBrief",
    "approve_private_canary",
    "assemble_episode_manifest",
    "canary_program_status",
    "initialize_episode_workspace",
    "private_canary_status",
    "record_private_canary",
]
