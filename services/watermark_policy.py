"""Stable fingerprints for watermark detection and repair policy."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from config import Settings
from services.media_integrity import sha256_file


POLICY_FINGERPRINT_SCHEMA_VERSION = 1
_PROJECT_DIR = Path(__file__).resolve().parents[1]
_REPAIR_IMPLEMENTATION_FILES = (
    _PROJECT_DIR / "services" / "renderer.py",
    _PROJECT_DIR / "services" / "video_inpainting.py",
    _PROJECT_DIR / "services" / "watermark_avoidance.py",
    _PROJECT_DIR / "services" / "watermark_quality.py",
    _PROJECT_DIR / "services" / "watermark_quarantine.py",
    _PROJECT_DIR / "services" / "media_integrity.py",
    _PROJECT_DIR / "services" / "subprocess_security.py",
    _PROJECT_DIR / "tools" / "clean_plate.py",
    _PROJECT_DIR / "tools" / "verify_removal.py",
)
_SCAN_IMPLEMENTATION_FILES = (_PROJECT_DIR / "services" / "renderer.py",)
_TEMPLATE_SUFFIXES = (
    ".wmtemplate.pgm",
    ".wmcontrast.pgm",
    ".wmpersist.pgm",
)
_CANARY_RESULT_FILENAME = "last-result.json"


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


def watermark_repair_policy_fingerprint(settings: Settings) -> str:
    """Bind source retirement to everything that can change repair success."""

    return _fingerprint(
        {
            "schema_version": POLICY_FINGERPRINT_SCHEMA_VERSION,
            "implementation": _file_manifest(_REPAIR_IMPLEMENTATION_FILES),
            "templates": _configured_template_manifest(settings),
            "settings": {
                "video_inpainting_backend": settings.video_inpainting_backend,
                "source_watermark_quality_profile": (
                    settings.source_watermark_quality_profile
                ),
                "source_watermark_selected_window_first": (
                    settings.source_watermark_selected_window_first
                ),
                "clean_plate_python_bin": str(settings.clean_plate_python_bin),
                "clean_plate_max_subject_pixels": (
                    settings.clean_plate_max_subject_pixels
                ),
                "clean_plate_max_guessed_share": (
                    settings.clean_plate_max_guessed_share
                ),
                "clean_plate_timeout_seconds": settings.clean_plate_timeout_seconds,
                "clean_plate_workers": settings.clean_plate_workers,
                "clean_plate_intermediate_crf": (
                    settings.clean_plate_intermediate_crf
                ),
                "clean_plate_scene_cut_threshold": (
                    settings.clean_plate_scene_cut_threshold
                ),
                "clean_plate_max_seam_excess": (
                    settings.clean_plate_max_seam_excess
                ),
                "clean_plate_max_flicker_excess": (
                    settings.clean_plate_max_flicker_excess
                ),
                "source_watermark_qa_preview_enabled": (
                    settings.source_watermark_qa_preview_enabled
                ),
                "remotion_video_bitrate_cap_bps": (
                    settings.remotion_video_bitrate_cap_bps
                ),
                "telegram_max_video_bytes": settings.telegram_max_video_bytes,
                "source_mark_refine_per_frame": (
                    settings.source_mark_refine_per_frame
                ),
                "source_mark_trim_min_seconds": (
                    settings.source_mark_trim_min_seconds
                ),
                "source_mark_max_crop_share": (
                    settings.source_mark_max_crop_share
                ),
                "source_mark_cover_max_share": (
                    settings.source_mark_cover_max_share
                ),
            },
        }
    )


def is_watermark_repair_rejection(reason: str) -> bool:
    """Return whether a retirement can change with watermark repair policy."""

    normalized = reason.casefold()
    return "watermark" in normalized or "sourcemarkunrepairable" in normalized


def watermark_cleanup_canary_ready(settings: Settings, source_account: str) -> bool:
    """Return whether the current canary authorizes automatic account cleanup.

    A disabled deployment canary leaves local development behaviour unchanged.
    When enabled, the exact repair-policy fingerprint and both the marked and
    clean per-account controls must be present in the latest owner-only result.
    """

    if not settings.source_watermark_canary_enabled:
        return True
    account = source_account.casefold().lstrip("@")
    root = settings.source_watermark_canary_dir.expanduser()
    path = root / _CANARY_RESULT_FILENAME
    if root.is_symlink() or path.is_symlink() or not path.is_file():
        return False
    try:
        metadata = path.stat(follow_symlinks=False)
        if stat.S_IMODE(metadata.st_mode) & 0o077:
            return False
        if hasattr(os, "getuid") and metadata.st_uid != os.getuid():
            return False
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(payload, dict) or payload.get("status") != "passed":
        return False
    if payload.get("policy_fingerprint") != watermark_repair_policy_fingerprint(
        settings
    ):
        return False
    for field in (
        "automatic_cleanup_accounts",
        "marked_control_accounts",
        "negative_control_accounts",
    ):
        values = payload.get(field)
        if not isinstance(values, list) or account not in values:
            return False
    return True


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
