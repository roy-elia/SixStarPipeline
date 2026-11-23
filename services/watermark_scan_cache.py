"""Private content-addressed cache for completed source-watermark scans."""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from config import Settings
from services.media_integrity import sha256_file


@dataclass(frozen=True, slots=True)
class WatermarkScanCacheKey:
    digest: str
    payload: dict[str, object]


class WatermarkScanCache:
    """Reuse only successful scans of identical bytes under identical policy."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def build_key(
        self,
        source_path: Path,
        *,
        source_account: str,
        scan_window: tuple[float, float],
        fallback_window: tuple[float, float],
        detector_version: str,
        policy_fingerprint: str,
    ) -> WatermarkScanCacheKey | None:
        if not self.settings.source_watermark_scan_cache_enabled:
            return None
        if not source_path.is_file() or source_path.is_symlink():
            return None
        payload: dict[str, object] = {
            "source_sha256": sha256_file(source_path),
            "source_account": source_account.casefold().lstrip("@"),
            "scan_window": [round(value, 6) for value in scan_window],
            "fallback_window": [round(value, 6) for value in fallback_window],
            "detector_version": detector_version,
            "policy_fingerprint": policy_fingerprint,
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        return WatermarkScanCacheKey(
            digest=hashlib.sha256(encoded).hexdigest(),
            payload=payload,
        )

    def load(self, key: WatermarkScanCacheKey | None) -> dict[str, Any] | None:
        if key is None:
            return None
        path = self._path(key)
        if not path.is_file() or path.is_symlink():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if payload["key"] != key.payload:
                return None
            if time.time() - float(payload["created_at"]) > (
                self.settings.source_watermark_scan_cache_ttl_seconds
            ):
                return None
            result = payload["result"]
            return result if isinstance(result, dict) else None
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            return None

    def store(self, key: WatermarkScanCacheKey | None, result: dict[str, Any]) -> None:
        if key is None:
            return
        path = self._path(key)
        root = path.parent
        if root.is_symlink():
            raise ValueError("watermark scan cache directory must not be a symlink")
        root.mkdir(parents=True, exist_ok=True)
        root.chmod(0o700)
        temp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(
                    {"created_at": time.time(), "key": key.payload, "result": result},
                    handle,
                    separators=(",", ":"),
                )
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            temp.replace(path)
            path.chmod(0o600)
        finally:
            temp.unlink(missing_ok=True)

    def _path(self, key: WatermarkScanCacheKey) -> Path:
        root = self.settings.source_watermark_scan_cache_dir.expanduser()
        if root.is_symlink():
            raise ValueError("watermark scan cache directory must not be a symlink")
        return root.resolve() / f"{key.digest}.json"
