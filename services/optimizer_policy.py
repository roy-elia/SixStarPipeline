"""Stable release fingerprints for metadata optimization policy."""

from __future__ import annotations

import hashlib
import json


OPTIMIZER_POLICY_SCHEMA_VERSION = 1
# Bump only when metadata generation, grounding, repair, or platform shaping
# changes. Hashing all of graph.py would rotate the epoch for unrelated render
# and publishing edits and hide useful current-policy evidence.
OPTIMIZER_POLICY_RELEASE = "2026-09-23.1"


def optimizer_metadata_policy_fingerprint() -> str:
    """Bind metadata outcome telemetry to the code that produced it."""

    payload = {
        "schema_version": OPTIMIZER_POLICY_SCHEMA_VERSION,
        "release": OPTIMIZER_POLICY_RELEASE,
    }
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


__all__ = [
    "OPTIMIZER_POLICY_RELEASE",
    "optimizer_metadata_policy_fingerprint",
]
