from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from services.original_analysis import load_and_validate_manifest


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _manifest(tmp_path: Path) -> Path:
    voice = tmp_path / "voice.wav"
    diagram = tmp_path / "diagram.png"
    voice.write_bytes(b"operator voice")
    diagram.write_bytes(b"original diagram")
    manifest = {
        "source_type": "original_analysis",
        "episode_id": "serve-pattern-001",
        "title": "Why the wide serve changes the next ball",
        "duration_seconds": 60,
        "cadence": "weekly",
        "series": "Alcaraz Attack — Original Analysis",
        "voice_kind": "operator_recorded",
        "voice_path": "voice.wav",
        "voice_sha256": _digest(voice),
        "fact_check_references": ["ATP match stats, 2026-09-20"],
        "segments": [
            {"role": "hook", "duration_seconds": 2, "heading": "Claim", "narration": "The wide serve wins the next ball.", "visual_path": None, "visual_kind": None, "visual_sha256": None},
            {"role": "context", "duration_seconds": 18, "heading": "Context", "narration": "Start with court position.", "visual_path": "diagram.png", "visual_kind": "original_diagram", "visual_sha256": _digest(diagram)},
            {"role": "evidence", "duration_seconds": 28, "heading": "Evidence", "narration": "The return lane opens the forehand.", "visual_path": "diagram.png", "visual_kind": "operator_owned", "visual_sha256": _digest(diagram)},
            {"role": "conclusion", "duration_seconds": 12, "heading": "Takeaway", "narration": "Watch the returner's first recovery step.", "visual_path": None, "visual_kind": None, "visual_sha256": None},
        ],
    }
    path = tmp_path / "episode.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return path


def test_original_analysis_requires_owned_voice_and_visual_checksums(tmp_path: Path) -> None:
    path = _manifest(tmp_path)

    manifest, root = load_and_validate_manifest(path)

    assert manifest.voice_kind == "operator_recorded"
    assert manifest.duration_seconds == 60
    assert root == tmp_path


def test_original_analysis_rejects_changed_asset(tmp_path: Path) -> None:
    path = _manifest(tmp_path)
    (tmp_path / "diagram.png").write_bytes(b"changed")

    with pytest.raises(ValueError, match="checksum mismatch"):
        load_and_validate_manifest(path)


def test_original_analysis_rejects_asset_symlink(tmp_path: Path) -> None:
    path = _manifest(tmp_path)
    outside = tmp_path.parent / "outside-diagram.png"
    outside.write_bytes((tmp_path / "diagram.png").read_bytes())
    (tmp_path / "diagram.png").unlink()
    (tmp_path / "diagram.png").symlink_to(outside)

    with pytest.raises(ValueError, match="missing or unsafe"):
        load_and_validate_manifest(path)
