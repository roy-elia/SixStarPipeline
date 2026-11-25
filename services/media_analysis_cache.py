"""Private TTL cache for local source-media analysis results."""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

from config import Settings
from models import SourceMediaAnalysis, SourceVideoAsset
from services.media_integrity import sha256_file
from services.watermark_policy import (
    is_watermark_repair_rejection,
    watermark_repair_policy_fingerprint,
)


ANALYSIS_CACHE_VERSION = "source-analysis-v19-short-edit-rescue"
REJECTION_CACHE_VERSION = "source-rejection-v2-short-edit-rescue"
REJECTION_CACHE_DIRNAME = "rejected"
FAILURE_BACKOFF_VERSION = "source-analysis-failure-v1"
FAILURE_BACKOFF_DIRNAME = "analysis-failures"
FAILURE_BACKOFF_THRESHOLD = 2
FAILURE_BACKOFF_BASE_SECONDS = 2 * 60 * 60
FAILURE_BACKOFF_MAX_SECONDS = 24 * 60 * 60


def _source_identity(source: SourceVideoAsset) -> str:
    """Return the stable 'platform:source_id' key used by both caches."""

    return f"{source.platform.value}:{source.source_id or str(source.video_url)}"


def _write_private_json(path: Path, payload: dict[str, object]) -> None:
    """Atomically write owner-only JSON into an owner-only directory."""

    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.is_symlink():
        raise ValueError("source analysis cache directory must not be a symlink")
    path.parent.chmod(0o700)
    temp_path = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    fd = os.open(temp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        temp_path.replace(path)
        path.chmod(0o600)
    finally:
        temp_path.unlink(missing_ok=True)


class SourceMediaAnalysisCache:
    """Reuse expensive local-vision verdicts only for identical media and settings."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def load(
        self,
        source: SourceVideoAsset,
        media_path: Path,
    ) -> SourceMediaAnalysis | None:
        if not self.settings.source_analysis_cache_enabled:
            return None
        path = self._path(source)
        if not path.is_file() or path.is_symlink():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if time.time() - float(payload["created_at"]) > (
                self.settings.source_analysis_cache_ttl_seconds
            ):
                return None
            if payload["source_sha256"] != sha256_file(media_path):
                return None
            if payload["settings_fingerprint"] != self._settings_fingerprint():
                return None
            return SourceMediaAnalysis.model_validate(payload["analysis"])
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            return None

    def store(
        self,
        source: SourceVideoAsset,
        media_path: Path,
        analysis: SourceMediaAnalysis,
    ) -> None:
        if not self.settings.source_analysis_cache_enabled:
            return
        payload = {
            "created_at": time.time(),
            "source_sha256": sha256_file(media_path),
            "settings_fingerprint": self._settings_fingerprint(),
            "analysis": analysis.model_dump(
                mode="json",
                exclude_computed_fields=True,
            ),
        }
        _write_private_json(self._path(source), payload)

    def _path(self, source: SourceVideoAsset) -> Path:
        digest = hashlib.sha256(
            _source_identity(source).encode("utf-8")
        ).hexdigest()
        root = self.settings.source_analysis_cache_dir.expanduser()
        if root.is_symlink():
            raise ValueError("source analysis cache directory must not be a symlink")
        return root.resolve() / f"{digest}.json"

    def _settings_fingerprint(self) -> str:
        return _analysis_settings_fingerprint(self.settings)


def _analysis_settings_fingerprint(settings: Settings) -> str:
    """Fingerprint every setting that changes how a source is analysed."""

    settings_payload = {
        "version": ANALYSIS_CACHE_VERSION,
        "vision_enabled": settings.source_vision_enabled,
        "vision_required": settings.source_vision_required,
        "vision_model": settings.source_vision_model,
        "vision_frame_count": settings.source_vision_frame_count,
        "vision_frame_width": settings.source_vision_frame_width,
        "vision_context_tokens": settings.source_vision_context_tokens,
        "creator_text_ocr_engine": settings.source_creator_text_ocr_engine,
        "burned_in_caption_gate": settings.source_burned_in_caption_gate_enabled,
        "vision_min_vertical_fit": settings.source_vision_min_vertical_fit_score,
        "motion_sample_fps": settings.source_motion_sample_fps,
        "max_scene_changes": settings.source_max_scene_change_count,
        "segment_mining_enabled": settings.source_segment_mining_enabled,
        "segment_max_duration": settings.source_segment_max_duration_seconds,
        "segment_target_duration": settings.source_segment_target_duration_seconds,
        "segment_scan_stride": settings.source_segment_scan_stride_seconds,
        "segment_visual_candidates": settings.source_segment_visual_candidate_count,
        "preview_enabled": settings.source_preview_enabled,
        "preview_max_height": settings.source_preview_max_height,
        "short_edit_rescue_enabled": settings.source_short_edit_rescue_enabled,
        "short_edit_rescue_min_seconds": (
            settings.source_short_edit_rescue_min_seconds
        ),
        "min_mean_motion": settings.source_min_mean_motion,
        "max_black_ratio": settings.source_max_black_frame_ratio,
        "gta_clip_check": (
            [
                settings.gta_clip_check_model,
                settings.gta_clip_check_frame_count,
                _gta_clip_check_version(),
            ]
            if settings.gta_clip_check_enabled
            else None
        ),
    }
    return _fingerprint(settings_payload)


def _gta_clip_check_version() -> list[object]:
    """The prompt version and examples, so new examples re-judge cached sources."""

    from services.gta_clip_check import NEGATIVE_EXAMPLES, PROMPT, PROMPT_VERSION

    return [PROMPT_VERSION, PROMPT, list(NEGATIVE_EXAMPLES)]


def _fingerprint(payload: dict[str, object]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class SourceRejectionCache:
    """Skip sources a local verdict already rejected, before paying to download them.

    The analysis cache is keyed on the media file's SHA-256, so it can only be
    consulted after the download it exists to avoid. This skip list is keyed on
    'platform:source_id' instead, plus a fingerprint of the settings that produced
    the verdict, so tightening or relaxing a gate reopens previously rejected
    sources on the next cycle. It shares the analysis cache's TTL.
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def is_rejected(self, source: SourceVideoAsset) -> bool:
        """Return whether an unexpired verdict under these settings rejected it."""

        return self.rejection_reason(source) is not None

    def rejection_reason(self, source: SourceVideoAsset) -> str | None:
        if not self.settings.source_analysis_cache_enabled:
            return None
        path = self._path(source)
        if not path.is_file() or path.is_symlink():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if time.time() - float(payload["created_at"]) > (
                self.settings.source_analysis_cache_ttl_seconds
            ):
                return None
            reason = payload["reason"]
            normalized_reason = str(reason) if reason else ""
            if is_watermark_repair_rejection(normalized_reason):
                if payload.get(
                    "watermark_rejection_policy"
                ) != self._watermark_rejection_policy_fingerprint():
                    return None
            elif payload["settings_fingerprint"] != self._settings_fingerprint():
                return None
            return normalized_reason or None
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            return None

    def record(self, source: SourceVideoAsset, *, reason: str) -> None:
        """Persist one deterministic negative verdict for this exact source."""

        if not self.settings.source_analysis_cache_enabled:
            return
        path = self._path(source)
        # _write_private_json hardens the file's own directory; the shared cache
        # root above it is created here so it never lands with default modes.
        path.parent.parent.mkdir(parents=True, exist_ok=True)
        path.parent.parent.chmod(0o700)
        payload = {
            "created_at": time.time(),
            "settings_fingerprint": self._settings_fingerprint(),
            "source_identity": _source_identity(source),
            "reason": reason[:300],
        }
        if is_watermark_repair_rejection(reason):
            payload["watermark_rejection_policy"] = (
                self._watermark_rejection_policy_fingerprint()
            )
        _write_private_json(path, payload)

    def _path(self, source: SourceVideoAsset) -> Path:
        digest = hashlib.sha256(
            _source_identity(source).encode("utf-8")
        ).hexdigest()
        root = self.settings.source_analysis_cache_dir.expanduser()
        if root.is_symlink():
            raise ValueError("source analysis cache directory must not be a symlink")
        return root.resolve() / REJECTION_CACHE_DIRNAME / f"{digest}.json"

    def _settings_fingerprint(self) -> str:
        """Cover the analysis inputs plus the thresholds that decide a verdict."""

        return _fingerprint(
            {
                "version": REJECTION_CACHE_VERSION,
                "analysis": _analysis_settings_fingerprint(self.settings),
                "min_score": self.settings.source_analysis_min_score,
                "vision_salvage_max_scene_changes": (
                    self.settings.source_vision_salvage_max_scene_change_count
                ),
                "vision_min_action_score": (
                    self.settings.source_vision_min_action_score
                ),
                "vision_min_viral_moment_score": (
                    self.settings.source_vision_min_viral_moment_score
                ),
                "rights_confirmed": self.settings.source_rights_confirmed,
                "inpainting_backend": self.settings.video_inpainting_backend,
                "watermark_quality_profile": (
                    self.settings.source_watermark_quality_profile
                ),
                "watermark_cleanup_accounts": sorted(
                    self.settings.source_watermark_cleanup_accounts
                ),
                # The two thresholds that decide whether a clean-plate repair is
                # accepted. Here so that relaxing either one reopens the sources
                # it had refused, on the next cycle, without anyone remembering
                # to clear a cache - which is the whole point of fingerprinting
                # a verdict rather than just dating it.
                "clean_plate_max_subject_pixels": (
                    self.settings.clean_plate_max_subject_pixels
                ),
                "clean_plate_max_guessed_share": (
                    self.settings.clean_plate_max_guessed_share
                ),
                # Hard-gate raises are recorded here too, so every threshold
                # that gate reads must reopen its verdicts when retuned -
                # lowering the bitrate floor to widen the candidate pool must
                # not leave the widened tier suppressed for a TTL.
                "min_duration": self.settings.min_source_duration_seconds,
                "max_duration": self.settings.max_source_duration_seconds,
                "short_edit_rescue_enabled": (
                    self.settings.source_short_edit_rescue_enabled
                ),
                "short_edit_rescue_min_seconds": (
                    self.settings.source_short_edit_rescue_min_seconds
                ),
                "min_short_edge": self.settings.source_min_short_edge_pixels,
                "min_long_edge": self.settings.source_min_long_edge_pixels,
                "min_fps": self.settings.source_min_fps,
                "min_bitrate": self.settings.source_min_video_bitrate_bps,
                "max_upscale": self.settings.source_max_upscale_factor,
                "upscale_rescue": self.settings.source_upscale_rescue_enabled,
                "upscale_target_width": (
                    self.settings.source_upscale_target_width
                ),
                "reject_ambiguous_aspect": (
                    self.settings.source_reject_ambiguous_aspect_ratios
                ),
                "vertical_max_aspect": (
                    self.settings.source_vertical_max_aspect_ratio
                ),
                "landscape_min_aspect": (
                    self.settings.source_landscape_min_aspect_ratio
                ),
            }
        )

    def _watermark_rejection_policy_fingerprint(self) -> str:
        """Bind a watermark retirement only to facts that can change its result."""

        return _fingerprint(
            {
                "version": REJECTION_CACHE_VERSION,
                "repair": watermark_repair_policy_fingerprint(self.settings),
                "rights_confirmed": self.settings.source_rights_confirmed,
                "watermark_cleanup_accounts": sorted(
                    self.settings.source_watermark_cleanup_accounts
                ),
            }
        )


class SourceAnalysisFailureBackoff:
    """Stop a source whose local analysis keeps raising from taking a vision slot.

    A raise is not a verdict, so the rejection cache never records it and the
    next cycle downloads and analyses the same source again. When the failure
    is deterministic - a vision answer that always fails its schema, say - the
    source takes the pool's vision slot every cycle and no other candidate is
    ever looked at. On 2026-10-16 one backup-pool source did this for 35
    cycles running.

    After FAILURE_BACKOFF_THRESHOLD consecutive failures the source is deferred,
    doubling from FAILURE_BACKOFF_BASE_SECONDS up to FAILURE_BACKOFF_MAX_SECONDS.
    A deferred source is still rejected, never accepted. A successful analysis,
    a change to how sources are analysed, or a record older than the analysis
    cache TTL clears the count.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.settings = settings
        self._clock = clock

    def deferral(self, source: SourceVideoAsset) -> tuple[int, float] | None:
        """Return (failure count, retry-at epoch) while the source is deferred."""

        record = self._load(source)
        if record is None:
            return None
        failures, last_failed_at = record
        if failures < FAILURE_BACKOFF_THRESHOLD:
            return None
        delay = min(
            FAILURE_BACKOFF_BASE_SECONDS
            * 2 ** (failures - FAILURE_BACKOFF_THRESHOLD),
            FAILURE_BACKOFF_MAX_SECONDS,
        )
        retry_at = last_failed_at + delay
        if self._clock() >= retry_at:
            return None
        return failures, retry_at

    def record_failure(self, source: SourceVideoAsset) -> None:
        """Count one more consecutive analysis failure for this source."""

        if not self.settings.source_analysis_cache_enabled:
            return
        record = self._load(source)
        failures = record[0] if record is not None else 0
        try:
            _write_private_json(
                self._path(source),
                {
                    "last_failed_at": self._clock(),
                    "failures": failures + 1,
                    "settings_fingerprint": self._settings_fingerprint(),
                    "source_identity": _source_identity(source),
                },
            )
        except (OSError, ValueError):
            # The backoff only saves vision time; never fail a cycle over it.
            return

    def clear(self, source: SourceVideoAsset) -> None:
        """Forget the failure count once the source has been analysed."""

        if not self.settings.source_analysis_cache_enabled:
            return
        try:
            self._path(source).unlink(missing_ok=True)
        except (OSError, ValueError):
            return

    def _load(self, source: SourceVideoAsset) -> tuple[int, float] | None:
        if not self.settings.source_analysis_cache_enabled:
            return None
        try:
            path = self._path(source)
            if not path.is_file() or path.is_symlink():
                return None
            payload = json.loads(path.read_text(encoding="utf-8"))
            if payload["settings_fingerprint"] != self._settings_fingerprint():
                return None
            last_failed_at = float(payload["last_failed_at"])
            if self._clock() - last_failed_at > (
                self.settings.source_analysis_cache_ttl_seconds
            ):
                return None
            failures = int(payload["failures"])
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            return None
        if failures < 1:
            return None
        return failures, last_failed_at

    def _path(self, source: SourceVideoAsset) -> Path:
        digest = hashlib.sha256(
            _source_identity(source).encode("utf-8")
        ).hexdigest()
        root = self.settings.source_analysis_cache_dir.expanduser()
        if root.is_symlink():
            raise ValueError("source analysis cache directory must not be a symlink")
        return root.resolve() / FAILURE_BACKOFF_DIRNAME / f"{digest}.json"

    def _settings_fingerprint(self) -> str:
        """Reset the count when anything that could change the outcome changes."""

        return _fingerprint(
            {
                "version": FAILURE_BACKOFF_VERSION,
                "analysis": _analysis_settings_fingerprint(self.settings),
                "vision_provider": self.settings.source_vision_provider,
                "vision_timeout": self.settings.source_vision_timeout_seconds,
            }
        )
