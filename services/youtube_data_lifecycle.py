"""YouTube authorization, deletion, and bounded data-retention controls."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from config import Settings, get_settings
from services.checkpoint_security import (
    dedicated_storage_path,
    ensure_dedicated_storage_directory,
    secure_private_file,
)
from services.creative_experiments import CreativeExperimentStore
from services.oauth_tokens import (
    AccessTokenSource,
    OAuthTokenStore,
    build_access_token_source,
)
from services.youtube_performance import YouTubePerformanceStore


YOUTUBE_REVOKE_URL = "https://oauth2.googleapis.com/revoke"
RAW_RETENTION_DAYS = 30
ACCEPTED_STATISTICS_RETENTION_DAYS = 36 * 30


class YouTubeDataLifecycleService:
    """Verify retained videos and delete data that is no longer permitted."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        client: httpx.AsyncClient | None = None,
        token_source: AccessTokenSource | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._client = client or httpx.AsyncClient(
            timeout=self.settings.request_timeout_seconds
        )
        self._owns_client = client is None
        self._token_source = token_source
        self._owns_token_source = False
        self.performance_path = dedicated_storage_path(
            self.settings.youtube_performance_ledger_path,
            "ledgers",
        )
        self.experiment_path = dedicated_storage_path(
            self.settings.creative_experiment_ledger_path,
            "ledgers",
        )
        requested = self.settings.youtube_data_lifecycle_receipt_path.expanduser()
        self.receipt_path = dedicated_storage_path(requested, "state")

    async def __aenter__(self) -> "YouTubeDataLifecycleService":
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_token_source and self._token_source is not None:
            await self._token_source.aclose()
        if self._owns_client:
            await self._client.aclose()

    def audit(self, *, now: datetime | None = None) -> dict[str, object]:
        instant = _utc(now or datetime.now(timezone.utc))
        snapshots = self._snapshots()
        receipt = self._read_receipt()
        last_checked = _parse_time(receipt.get("checked_at"))
        retention_days = self.retention_days
        cutoff = instant - timedelta(days=retention_days)
        return {
            "checked_at": instant.isoformat(),
            "stored_snapshots": len(snapshots),
            "stored_videos": len({snapshot.video_id for snapshot in snapshots}),
            "rows_past_retention": sum(snapshot.fetched_at < cutoff for snapshot in snapshots),
            "retention_days": retention_days,
            "derived_metrics_compliance_accepted": (
                self.settings.youtube_derived_metrics_compliance_accepted
            ),
            "last_reconciled_at": last_checked.isoformat() if last_checked else None,
            "reconciliation_due": (
                last_checked is None
                or instant - last_checked
                >= timedelta(days=self.settings.youtube_data_lifecycle_interval_days)
            ),
        }

    @property
    def retention_days(self) -> int:
        return (
            ACCEPTED_STATISTICS_RETENTION_DAYS
            if self.settings.youtube_derived_metrics_compliance_accepted
            else RAW_RETENTION_DAYS
        )

    async def reconcile(
        self,
        *,
        apply: bool,
        now: datetime | None = None,
    ) -> dict[str, object]:
        instant = _utc(now or datetime.now(timezone.utc))
        snapshots = self._snapshots()
        video_ids = sorted({snapshot.video_id for snapshot in snapshots})
        available: set[str] = set()
        token_source = self._get_token_source()
        token = await token_source.access_token()
        for index in range(0, len(video_ids), 50):
            batch = video_ids[index : index + 50]
            response = await self._client.get(
                f"{str(self.settings.youtube_api_base_url).rstrip('/')}/videos",
                params={"part": "id", "id": ",".join(batch)},
                headers={"Authorization": f"Bearer {token}"},
            )
            response.raise_for_status()
            payload = response.json()
            items = payload.get("items") if isinstance(payload, dict) else None
            if not isinstance(items, list):
                raise ValueError("YouTube lifecycle response did not contain items")
            available.update(
                str(item["id"])
                for item in items
                if isinstance(item, dict) and isinstance(item.get("id"), str)
            )
        missing = set(video_ids) - available
        cutoff = instant - timedelta(days=self.retention_days)
        deleted_missing_snapshots = 0
        deleted_missing_experiments = 0
        deleted_expired_snapshots = 0
        deleted_expired_experiments = 0
        if apply:
            if self.performance_path.is_file():
                performance = YouTubePerformanceStore(self.settings)
                deleted_missing_snapshots = performance.delete_video_ids(missing)
                deleted_expired_snapshots = performance.delete_fetched_before(cutoff)
            if self.experiment_path.is_file():
                experiments = CreativeExperimentStore(self.settings)
                deleted_missing_experiments = experiments.delete_video_ids(missing)
                deleted_expired_experiments = experiments.delete_published_before(cutoff)
        result: dict[str, object] = {
            "checked_at": instant.isoformat(),
            "applied": apply,
            "authorization_verified": True,
            "videos_checked": len(video_ids),
            "missing_videos": len(missing),
            "retention_days": self.retention_days,
            "deleted_missing_snapshots": deleted_missing_snapshots,
            "deleted_missing_experiments": deleted_missing_experiments,
            "deleted_expired_snapshots": deleted_expired_snapshots,
            "deleted_expired_experiments": deleted_expired_experiments,
        }
        if apply:
            self._write_receipt(result)
        return result

    async def revoke_and_delete(self) -> dict[str, object]:
        store = OAuthTokenStore(self.settings.oauth_token_store_path)
        record = store.load("youtube")
        if record is None:
            revoked = False
        else:
            token = record.refresh_token or record.access_token
            response = await self._client.post(
                YOUTUBE_REVOKE_URL,
                data={"token": token},
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            if response.status_code not in {200, 400}:
                response.raise_for_status()
            # Google returns 400 when the supplied token is already invalid.
            # In either case the grant can no longer authorize API access, so
            # local deletion must still proceed.
            revoked = response.status_code == 200
        deleted_snapshots = (
            YouTubePerformanceStore(self.settings).delete_all()
            if self.performance_path.is_file()
            else 0
        )
        deleted_experiments = (
            CreativeExperimentStore(self.settings).delete_all()
            if self.experiment_path.is_file()
            else 0
        )
        token_deleted = store.delete("youtube")
        result = {
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "provider_revoked": revoked,
            "local_token_deleted": token_deleted,
            "deleted_snapshots": deleted_snapshots,
            "deleted_experiments": deleted_experiments,
        }
        self._write_receipt(result)
        return result

    def _read_receipt(self) -> dict[str, Any]:
        try:
            secure_private_file(self.receipt_path, category="state")
            payload = json.loads(self.receipt_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, UnicodeDecodeError, json.JSONDecodeError):
            return {}
        return payload if isinstance(payload, dict) else {}

    def _get_token_source(self) -> AccessTokenSource:
        if self._token_source is None:
            self._token_source = build_access_token_source(
                "youtube", self.settings, client=self._client
            )
            self._owns_token_source = True
        return self._token_source

    def _snapshots(self) -> list[Any]:
        if not self.performance_path.is_file():
            return []
        return YouTubePerformanceStore(self.settings).snapshots()

    def _write_receipt(self, payload: dict[str, object]) -> None:
        encoded = (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8")
        ensure_dedicated_storage_directory(
            self.settings.youtube_data_lifecycle_receipt_path.expanduser().parent,
            "state",
        )
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{self.receipt_path.name}.",
            dir=self.receipt_path.parent,
        )
        temporary = Path(temporary_name)
        try:
            os.fchmod(descriptor, 0o600)
            offset = 0
            while offset < len(encoded):
                offset += os.write(descriptor, encoded[offset:])
            os.fsync(descriptor)
            os.close(descriptor)
            descriptor = -1
            os.replace(temporary, self.receipt_path)
            secure_private_file(self.receipt_path, category="state")
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            temporary.unlink(missing_ok=True)


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("YouTube lifecycle timestamps must be timezone-aware")
    return value.astimezone(timezone.utc)


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return _utc(datetime.fromisoformat(value))
    except (ValueError, TypeError):
        return None


__all__ = [
    "ACCEPTED_STATISTICS_RETENTION_DAYS",
    "RAW_RETENTION_DAYS",
    "YouTubeDataLifecycleService",
]
