"""Tests for the private content-addressed watermark scan cache."""

from __future__ import annotations

from config import Settings
from services.watermark_scan_cache import WatermarkScanCache


def _settings(tmp_path) -> Settings:
    return Settings(
        mock_mode=True,
        render_output_dir=tmp_path,
        source_watermark_scan_cache_dir=tmp_path / "watermark-scans",
        _env_file=None,
    )


def test_cache_round_trip_is_content_and_policy_bound(tmp_path) -> None:
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source-bytes")
    cache = WatermarkScanCache(_settings(tmp_path))
    key = cache.build_key(
        source,
        source_account="@Creator",
        scan_window=(0.0, 64.0),
        fallback_window=(16.75, 58.0),
        detector_version="v1",
        policy_fingerprint="policy-a",
    )
    result = {"regions": [{"footprint": ["AAE="]}], "note": None}

    cache.store(key, result)

    assert cache.load(key) == result
    changed = cache.build_key(
        source,
        source_account="creator",
        scan_window=(0.0, 63.0),
        fallback_window=(16.75, 58.0),
        detector_version="v1",
        policy_fingerprint="policy-a",
    )
    assert cache.load(changed) is None
    changed_policy = cache.build_key(
        source,
        source_account="creator",
        scan_window=(0.0, 64.0),
        fallback_window=(16.75, 58.0),
        detector_version="v1",
        policy_fingerprint="policy-b",
    )
    assert cache.load(changed_policy) is None


def test_corrupt_cache_entry_is_a_miss(tmp_path) -> None:
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source-bytes")
    cache = WatermarkScanCache(_settings(tmp_path))
    key = cache.build_key(
        source,
        source_account="creator",
        scan_window=(0.0, 10.0),
        fallback_window=(0.0, 10.0),
        detector_version="v1",
        policy_fingerprint="policy-a",
    )
    assert key is not None
    path = cache._path(key)
    path.parent.mkdir(parents=True)
    path.write_text("not-json", encoding="utf-8")

    assert cache.load(key) is None
