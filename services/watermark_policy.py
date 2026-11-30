"""Stable fingerprints for watermark detection and avoidance policy."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from config import Settings
from services.media_integrity import sha256_file


POLICY_FINGERPRINT_SCHEMA_VERSION = 1
_PROJECT_DIR = Path(__file__).resolve().parents[1]
_HANDLING_IMPLEMENTATION_FILES = (
    _PROJECT_DIR / "services" / "renderer.py",
    _PROJECT_DIR / "services" / "watermark_avoidance.py",
    _PROJECT_DIR / "services" / "watermark_quality.py",
    _PROJECT_DIR / "services" / "media_integrity.py",
    _PROJECT_DIR / "services" / "subprocess_security.py",
)
_SCAN_IMPLEMENTATION_FILES = (_PROJECT_DIR / "services" / "renderer.py",)
_TEMPLATE_SUFFIXES = (
    ".wmtemplate.pgm",
    ".wmcontrast.pgm",
    ".wmpersist.pgm",
)


def watermark_scan_policy_fingerprint(
    *,
    detector_version: str,
    detector_parameters: Mapping[str, object],
    template_paths: Sequence[Path],
) -> str:
    """Bind a scan verdict to its code policy and exact template bytes."""

    return _fingerprint(
        {
            "schema_version": POLICY_FINGERPRINT_SCHEMA_VERSION,
            "detector_version": detector_version,
            "detector_parameters": detector_parameters,
            "implementation": _file_manifest(_SCAN_IMPLEMENTATION_FILES),
            "templates": _file_manifest(template_paths),
        }
    )


def watermark_handling_policy_fingerprint(settings: Settings) -> str:
    """Bind source retirement to everything that can change how a mark is handled."""

    return _fingerprint(
        {
            "schema_version": POLICY_FINGERPRINT_SCHEMA_VERSION,
            "implementation": _file_manifest(_HANDLING_IMPLEMENTATION_FILES),
            "templates": _configured_template_manifest(settings),
            "settings": {
                "source_watermark_quality_profile": (
                    settings.source_watermark_quality_profile
                ),
                "source_watermark_selected_window_first": (
                    settings.source_watermark_selected_window_first
                ),
                "remotion_video_bitrate_cap_bps": (
                    settings.remotion_video_bitrate_cap_bps
                ),
                "telegram_max_video_bytes": settings.telegram_max_video_bytes,
                "source_mark_trim_min_seconds": (
                    settings.source_mark_trim_min_seconds
                ),
                "source_mark_max_crop_share": (
                    settings.source_mark_max_crop_share
                ),
            },
        }
    )


def is_watermark_rejection(reason: str) -> bool:
    """Return whether a retirement can change with watermark handling policy."""

    normalized = reason.casefold()
    return "watermark" in normalized or "sourcemarkunrepairable" in normalized


def _configured_template_manifest(settings: Settings) -> list[dict[str, object]]:
    root = settings.source_watermark_template_dir.expanduser()
    if root.is_symlink() or not root.is_dir():
        return []
    paths = [
        path
        for path in root.iterdir()
        if path.is_file()
        and not path.is_symlink()
        and path.name.endswith(_TEMPLATE_SUFFIXES)
    ]
    return _file_manifest(paths)


def _file_manifest(paths: Sequence[Path]) -> list[dict[str, object]]:
    manifest: list[dict[str, object]] = []
    for path in sorted(paths, key=lambda item: (item.name, str(item))):
        entry: dict[str, object] = {"name": path.name}
        try:
            if path.is_symlink() or not path.is_file():
                entry["state"] = "unavailable"
            else:
                entry["sha256"] = sha256_file(path)
        except OSError:
            entry["state"] = "unavailable"
        manifest.append(entry)
    return manifest


def _fingerprint(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
