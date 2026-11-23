"""Private TTL cache for normalized scraper results."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator
from uuid import uuid4

from config import Settings
from models import Platform, SourceVideoAsset


class ScrapeResultCache:
    """Avoid repeated paid discovery calls for identical account inputs."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def load(
        self,
        *,
        account: str,
        platform: Platform,
        actor_id: str,
        ttl_seconds: int | None = None,
    ) -> list[SourceVideoAsset] | None:
        if not self.settings.scraper_cache_enabled:
            return None
        effective_ttl = (
            self.settings.scraper_cache_ttl_seconds
            if ttl_seconds is None
            else ttl_seconds
        )
        if effective_ttl < 0:
            raise ValueError("scraper cache TTL cannot be negative")
        path = self._path(account=account, platform=platform, actor_id=actor_id)
        if not path.exists() or not path.is_file() or path.is_symlink():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            created_at = float(payload["created_at"])
            if time.time() - created_at > effective_ttl:
                return None
            videos = payload["videos"]
            if not isinstance(videos, list):
                return None
            return [SourceVideoAsset.model_validate(video) for video in videos]
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            return None

    def store(
        self,
        *,
        account: str,
        platform: Platform,
        actor_id: str,
        videos: list[SourceVideoAsset],
    ) -> None:
        if not self.settings.scraper_cache_enabled:
            return
        path = self._path(account=account, platform=platform, actor_id=actor_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.parent.is_symlink():
            raise ValueError("scraper cache directory must not be a symlink")
        path.parent.chmod(0o700)
        payload = {
            "created_at": time.time(),
            "videos": [
                video.model_dump(mode="json", exclude_computed_fields=True)
                for video in videos
            ],
        }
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

    @asynccontextmanager
    async def lock(
        self,
        *,
        account: str,
        platform: Platform,
        actor_id: str,
    ) -> AsyncIterator[None]:
        """Serialize identical cache misses across processes before paid Actor runs."""

        if not self.settings.scraper_cache_enabled:
            yield
            return
        cache_path = self._path(
            account=account,
            platform=platform,
            actor_id=actor_id,
        )
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.parent.chmod(0o700)
        lock_path = cache_path.with_suffix(".lock")
        if lock_path.is_symlink():
            raise ValueError("scraper cache lock must not be a symlink")
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            await asyncio.to_thread(fcntl.flock, fd, fcntl.LOCK_EX)
            yield
        finally:
            await asyncio.to_thread(fcntl.flock, fd, fcntl.LOCK_UN)
            os.close(fd)

    def _path(self, *, account: str, platform: Platform, actor_id: str) -> Path:
        identity = (
            f"{platform.value}:{account.casefold()}:{actor_id}:"
            f"{self.settings.apify_max_items}:{self.settings.apify_oldest_post_age_days}"
        )
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        cache_root = self.settings.scraper_cache_dir.expanduser()
        if cache_root.is_symlink():
            raise ValueError("scraper cache directory must not be a symlink")
        return cache_root.resolve() / f"{digest}.json"
