"""Watermark policy fingerprints follow exact code and template inputs."""

import json

import services.watermark_policy as watermark_policy

from config import Settings
from services.watermark_policy import (
    watermark_cleanup_canary_ready,
    watermark_repair_policy_fingerprint,
    watermark_scan_policy_fingerprint,
)


def test_scan_policy_changes_with_template_bytes(tmp_path) -> None:
    template = tmp_path / "creator.wmtemplate.pgm"
    template.write_bytes(b"first")
    first = watermark_scan_policy_fingerprint(
        detector_version="v1",
        detector_parameters={"threshold": 0.6},
        template_paths=(template,),
    )

    template.write_bytes(b"second")
    second = watermark_scan_policy_fingerprint(
        detector_version="v1",
        detector_parameters={"threshold": 0.6},
        template_paths=(template,),
    )

    assert first != second


def test_scan_policy_changes_with_detector_implementation_bytes(
    tmp_path,
    monkeypatch,
) -> None:
    implementation = tmp_path / "detector.py"
    implementation.write_bytes(b"first")
    monkeypatch.setattr(
        watermark_policy,
        "_SCAN_IMPLEMENTATION_FILES",
        (implementation,),
    )
    first = watermark_scan_policy_fingerprint(
        detector_version="v1",
        detector_parameters={"threshold": 0.6},
        template_paths=(),
    )

    implementation.write_bytes(b"second")
    second = watermark_scan_policy_fingerprint(
        detector_version="v1",
        detector_parameters={"threshold": 0.6},
        template_paths=(),
    )

    assert first != second


def test_repair_policy_changes_with_runtime_settings(tmp_path) -> None:
    templates = tmp_path / "templates"
    templates.mkdir()
    base = Settings(
        mock_mode=True,
        source_watermark_template_dir=templates,
        clean_plate_workers=4,
        _env_file=None,
    )
    changed = base.model_copy(update={"clean_plate_workers": 2})

    assert watermark_repair_policy_fingerprint(
        base
    ) != watermark_repair_policy_fingerprint(changed)


def test_enabled_canary_requires_current_two_sided_account_coverage(tmp_path) -> None:
    canary = tmp_path / "canary"
    canary.mkdir(mode=0o700)
    settings = Settings(
        mock_mode=True,
        source_watermark_canary_enabled=True,
        source_watermark_canary_dir=canary,
        source_watermark_template_dir=tmp_path / "templates",
        _env_file=None,
    )
    result = canary / "last-result.json"
    payload = {
        "status": "passed",
        "policy_fingerprint": watermark_repair_policy_fingerprint(settings),
        "automatic_cleanup_accounts": ["example_creator_c"],
        "marked_control_accounts": ["example_creator_c"],
        "negative_control_accounts": [],
    }
    result.write_text(json.dumps(payload), encoding="utf-8")
    result.chmod(0o600)

    assert watermark_cleanup_canary_ready(settings, "example_creator_c") is False

    payload["negative_control_accounts"] = ["example_creator_c"]
    result.write_text(json.dumps(payload), encoding="utf-8")
    result.chmod(0o600)
    assert watermark_cleanup_canary_ready(settings, "@example_creator_c") is True

    result.write_text(
        json.dumps({**payload, "policy_fingerprint": "stale"}),
        encoding="utf-8",
    )
    result.chmod(0o600)
    assert watermark_cleanup_canary_ready(settings, "example_creator_c") is False


def test_disabled_canary_does_not_gate_local_cleanup(tmp_path) -> None:
    settings = Settings(
        mock_mode=True,
        source_watermark_canary_enabled=False,
        source_watermark_canary_dir=tmp_path / "missing",
        _env_file=None,
    )

    assert watermark_cleanup_canary_ready(settings, "example_creator_c") is True
