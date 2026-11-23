"""Hermetic quality-gate benchmarking and threshold calibration.

This module turns human-reviewed source examples into a labeled benchmark set,
replays the *existing* metadata/ffprobe/vision gate over that set with zero
network or paid API calls, and recommends gate thresholds derived only from the
labeled data. It reuses the sanitization and filesystem-hardening helpers from
:mod:`services.quality_benchmark` and the real gate from
:mod:`services.source_quality`; it never re-runs media analysis, so evaluation
relies entirely on the ``media_analysis`` already recorded on each case.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence
from urllib.parse import urlsplit
from uuid import uuid4

from config import Settings, get_settings
from models import SourceVideoAsset
from services.quality_benchmark import (
    ReviewDecision,
    _assert_no_symlinks,
    _fsync_directory,
    _sanitize_optional_text,
)
from services.source_quality import (
    filter_source_quality,
    source_content_score,
)


DEFAULT_MAX_CASES = 5_000
SCHEMA_VERSION = 1
MAX_NOTE_LENGTH = 500


# --------------------------------------------------------------------------- #
# Labeled benchmark case format (part a)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class BenchmarkCase:
    """One labeled source example paired with its recorded feature vector."""

    label: ReviewDecision
    asset: SourceVideoAsset
    case_id: str
    note: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": SCHEMA_VERSION,
            "label": self.label.value,
            "case_id": self.case_id,
            "note": self.note,
            "asset": self.asset.model_dump(
                mode="json", exclude_computed_fields=True
            ),
        }


def case_fingerprint(asset: SourceVideoAsset) -> str:
    """Return a stable content id used as the on-disk case filename."""

    identity = asset.source_id or str(asset.video_url)
    return hashlib.sha256(
        f"{asset.platform.value}\0{identity}".encode("utf-8")
    ).hexdigest()


def parse_recorded_asset(text: str) -> SourceVideoAsset:
    """Validate a recorded source asset, tolerating serialized computed fields.

    Pipeline dumps use ``exclude_computed_fields=True``, but a human may hand a
    plain ``model_dump_json()`` payload whose computed fields would otherwise be
    rejected by the strict schema. Those read-only keys are dropped before
    validation; no other field is altered.
    """

    payload = json.loads(text)
    if not isinstance(payload, dict):
        raise ValueError("recorded asset must be a JSON object")
    for key in ("engagement_score", "weighted_engagement_rate"):
        payload.pop(key, None)
    analysis = payload.get("media_analysis")
    if isinstance(analysis, dict):
        analysis.pop("quality_score", None)
    return SourceVideoAsset.model_validate(payload)


def _sanitize_asset(asset: SourceVideoAsset) -> SourceVideoAsset:
    """Strip URL query/userinfo and redact tokens before an asset is persisted.

    The asset is dumped, mutated as plain data, and re-validated so the rebuilt
    ``video_url`` is a proper ``HttpUrl`` rather than an unvalidated string.
    """

    parsed = urlsplit(str(asset.video_url))
    host = (parsed.hostname or "").casefold()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    payload = asset.model_dump(mode="json", exclude_computed_fields=True)
    payload["video_url"] = f"{parsed.scheme.casefold()}://{host}{parsed.path or '/'}"
    payload["origin_account"] = (
        _sanitize_optional_text(asset.origin_account) or "[redacted]"
    )
    payload["audio_id"] = _sanitize_optional_text(asset.audio_id) or "[redacted]"
    payload["raw_transcript"] = (
        _sanitize_optional_text(asset.raw_transcript) or "[redacted]"
    )
    return SourceVideoAsset.model_validate(payload)


def save_benchmark_case(
    directory: Path,
    *,
    asset: SourceVideoAsset,
    label: ReviewDecision,
    note: str | None = None,
) -> Path:
    """Atomically persist one sanitized labeled case with private permissions."""

    label = ReviewDecision(label)
    note = _bounded_note(note)
    sanitized = _sanitize_asset(asset)
    case = BenchmarkCase(
        label=label,
        asset=sanitized,
        case_id=case_fingerprint(sanitized),
        note=note,
    )
    target_dir = _prepare_directory(directory)
    destination = target_dir / f"{case.case_id}.json"
    _assert_no_symlinks(destination)
    payload = json.dumps(case.to_dict(), indent=2, sort_keys=True) + "\n"
    _atomic_write_private(destination, payload)
    return destination


def load_benchmark_cases(
    directory: Path,
    *,
    max_cases: int = DEFAULT_MAX_CASES,
) -> list[BenchmarkCase]:
    """Load every labeled case from a local directory. No network is performed."""

    if max_cases < 1:
        raise ValueError("max_cases must be at least one")
    resolved = directory.expanduser()
    if not resolved.is_absolute():
        resolved = Path.cwd() / resolved
    _assert_no_symlinks(resolved)
    if not resolved.is_dir():
        return []
    cases: list[BenchmarkCase] = []
    for path in sorted(resolved.glob("*.json")):
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"benchmark case must be a regular file: {path.name}")
        if len(cases) >= max_cases:
            raise ValueError(
                f"benchmark set exceeds the {max_cases} case safety limit"
            )
        cases.append(_load_case_file(path))
    return cases


def _load_case_file(path: Path) -> BenchmarkCase:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"benchmark case is unreadable: {path.name}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"benchmark case is not an object: {path.name}")
    label = ReviewDecision(str(payload.get("label")))
    asset = SourceVideoAsset.model_validate(payload.get("asset"))
    case_id = str(payload.get("case_id") or case_fingerprint(asset))
    note = _bounded_note(payload.get("note"))
    return BenchmarkCase(label=label, asset=asset, case_id=case_id, note=note)


# --------------------------------------------------------------------------- #
# Gate evaluation harness (part b)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class CaseOutcome:
    """The predicted and true disposition of one benchmark case."""

    case_id: str
    platform: str
    predicted_accept: bool
    label: ReviewDecision
    reason: str | None

    @property
    def is_false_accept(self) -> bool:
        return self.predicted_accept and self.label is ReviewDecision.REJECTED

    @property
    def is_false_reject(self) -> bool:
        return not self.predicted_accept and self.label is ReviewDecision.APPROVED


@dataclass(frozen=True, slots=True)
class GateEvaluationReport:
    """Confusion-matrix style report of the gate over the labeled set."""

    total: int
    approved: int
    rejected: int
    true_positives: int
    false_positives: int
    true_negatives: int
    false_negatives: int
    precision: float | None
    recall: float | None
    accuracy: float | None
    false_accepts: tuple[CaseOutcome, ...]
    false_rejects: tuple[CaseOutcome, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": SCHEMA_VERSION,
            "total": self.total,
            "approved": self.approved,
            "rejected": self.rejected,
            "true_positives": self.true_positives,
            "false_positives": self.false_positives,
            "true_negatives": self.true_negatives,
            "false_negatives": self.false_negatives,
            "precision": self.precision,
            "recall": self.recall,
            "accuracy": self.accuracy,
            "false_accepts": [
                {"case_id": o.case_id, "platform": o.platform, "reason": o.reason}
                for o in self.false_accepts
            ],
            "false_rejects": [
                {"case_id": o.case_id, "platform": o.platform, "reason": o.reason}
                for o in self.false_rejects
            ],
        }


def classify_case(case: BenchmarkCase, *, settings: Settings) -> CaseOutcome:
    """Run the real gate over a single case and record accept/reject + reason."""

    kept, logs = filter_source_quality([case.asset], settings=settings)
    accepted = bool(kept)
    reason = None if accepted else ("; ".join(logs) if logs else "rejected by gate")
    return CaseOutcome(
        case_id=case.case_id,
        platform=case.asset.platform.value,
        predicted_accept=accepted,
        label=case.label,
        reason=reason,
    )


def evaluate_source_gate(
    cases: Sequence[BenchmarkCase],
    *,
    settings: Settings | None = None,
) -> GateEvaluationReport:
    """Replay the current gate over every case and compute precision/recall."""

    settings = settings or get_settings()
    outcomes = [classify_case(case, settings=settings) for case in cases]
    tp = sum(
        o.predicted_accept and o.label is ReviewDecision.APPROVED for o in outcomes
    )
    fp = sum(o.is_false_accept for o in outcomes)
    tn = sum(
        not o.predicted_accept and o.label is ReviewDecision.REJECTED
        for o in outcomes
    )
    fn = sum(o.is_false_reject for o in outcomes)
    approved = sum(o.label is ReviewDecision.APPROVED for o in outcomes)
    return GateEvaluationReport(
        total=len(outcomes),
        approved=approved,
        rejected=len(outcomes) - approved,
        true_positives=tp,
        false_positives=fp,
        true_negatives=tn,
        false_negatives=fn,
        precision=_ratio(tp, tp + fp),
        recall=_ratio(tp, tp + fn),
        accuracy=_ratio(tp + tn, len(outcomes)),
        false_accepts=tuple(o for o in outcomes if o.is_false_accept),
        false_rejects=tuple(o for o in outcomes if o.is_false_reject),
    )


# --------------------------------------------------------------------------- #
# Threshold calibration from labeled data only (part c)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class ThresholdRecommendation:
    """A ``>= threshold`` accept rule recommended from labeled examples only."""

    feature: str
    setting: str
    recommended_threshold: float | None
    achieved_precision: float | None
    achieved_recall: float | None
    target_precision: float
    approved_support: int
    rejected_support: int
    meets_target: bool
    reason: str

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": SCHEMA_VERSION,
            "feature": self.feature,
            "setting": self.setting,
            "recommended_threshold": self.recommended_threshold,
            "achieved_precision": self.achieved_precision,
            "achieved_recall": self.achieved_recall,
            "target_precision": self.target_precision,
            "approved_support": self.approved_support,
            "rejected_support": self.rejected_support,
            "meets_target": self.meets_target,
            "reason": self.reason,
        }


def quality_score_feature(case: BenchmarkCase) -> float | None:
    """Recorded combined media quality score, or ``None`` when unanalyzed."""

    analysis = case.asset.media_analysis
    return float(analysis.quality_score) if analysis is not None else None


def action_score_feature(case: BenchmarkCase) -> float | None:
    """Metadata tennis-action content score for the case."""

    return float(source_content_score(case.asset))


def recommend_threshold(
    cases: Sequence[BenchmarkCase],
    *,
    feature: Callable[[BenchmarkCase], float | None],
    feature_name: str,
    setting: str,
    target_precision: float = 1.0,
    min_samples: int = 20,
) -> ThresholdRecommendation:
    """Recommend the lowest ``>=`` threshold reaching ``target_precision``.

    Only labeled cases drive the result. The rule maximizes recall subject to a
    precision floor, so it prefers *rejecting* borderline sources (fail-closed).
    Cases whose feature is ``None`` are excluded from that feature's calibration.
    """

    if not 0.0 < target_precision <= 1.0:
        raise ValueError("target_precision must be within (0, 1]")
    samples = [
        (value, case.label)
        for case in cases
        if (value := feature(case)) is not None
    ]
    approved = [v for v, label in samples if label is ReviewDecision.APPROVED]
    rejected = [v for v, label in samples if label is ReviewDecision.REJECTED]
    base = ThresholdRecommendation(
        feature=feature_name,
        setting=setting,
        recommended_threshold=None,
        achieved_precision=None,
        achieved_recall=None,
        target_precision=target_precision,
        approved_support=len(approved),
        rejected_support=len(rejected),
        meets_target=False,
        reason="insufficient labeled data for calibration",
    )
    if len(samples) < min_samples or not approved or not rejected:
        return base

    candidates = _candidate_thresholds([v for v, _ in samples])
    best: tuple[float, float, float] | None = None  # (threshold, precision, recall)
    best_any: tuple[float, float, float] | None = None
    for threshold in candidates:
        tp = sum(v >= threshold for v in approved)
        fp = sum(v >= threshold for v in rejected)
        precision = _ratio(tp, tp + fp)
        recall = _ratio(tp, len(approved))
        if precision is None or recall is None:
            continue
        scored = (threshold, precision, recall)
        if best_any is None or _better_unconstrained(scored, best_any):
            best_any = scored
        if precision + 1e-9 >= target_precision:
            if best is None or _better_at_target(scored, best):
                best = scored

    if best is not None:
        threshold, precision, recall = best
        return ThresholdRecommendation(
            feature=feature_name,
            setting=setting,
            recommended_threshold=round(threshold, 4),
            achieved_precision=round(precision, 4),
            achieved_recall=round(recall, 4),
            target_precision=target_precision,
            approved_support=len(approved),
            rejected_support=len(rejected),
            meets_target=True,
            reason="lowest threshold meeting target precision with best recall",
        )
    if best_any is not None:
        threshold, precision, recall = best_any
        return ThresholdRecommendation(
            feature=feature_name,
            setting=setting,
            recommended_threshold=round(threshold, 4),
            achieved_precision=round(precision, 4),
            achieved_recall=round(recall, 4),
            target_precision=target_precision,
            approved_support=len(approved),
            rejected_support=len(rejected),
            meets_target=False,
            reason="labels are not separable at the target precision",
        )
    return base


def recommend_min_quality_score(
    cases: Sequence[BenchmarkCase],
    *,
    target_precision: float = 1.0,
    min_samples: int = 20,
) -> ThresholdRecommendation:
    return recommend_threshold(
        cases,
        feature=quality_score_feature,
        feature_name="media_analysis.quality_score",
        setting="source_analysis_min_score",
        target_precision=target_precision,
        min_samples=min_samples,
    )


def recommend_min_action_score(
    cases: Sequence[BenchmarkCase],
    *,
    target_precision: float = 1.0,
    min_samples: int = 20,
) -> ThresholdRecommendation:
    return recommend_threshold(
        cases,
        feature=action_score_feature,
        feature_name="source_content_score",
        setting="min_source_action_score",
        target_precision=target_precision,
        min_samples=min_samples,
    )


def calibration_summary(
    cases: Sequence[BenchmarkCase],
    *,
    target_precision: float = 1.0,
    min_samples: int = 20,
) -> dict[str, object]:
    """Bundle every threshold recommendation into one aggregate-only payload."""

    return {
        "schema_version": SCHEMA_VERSION,
        "total_cases": len(cases),
        "recommendations": [
            recommend_min_quality_score(
                cases, target_precision=target_precision, min_samples=min_samples
            ).to_dict(),
            recommend_min_action_score(
                cases, target_precision=target_precision, min_samples=min_samples
            ).to_dict(),
        ],
    }


# --------------------------------------------------------------------------- #
# Internal helpers
# --------------------------------------------------------------------------- #
def _candidate_thresholds(values: Sequence[float]) -> list[float]:
    ordered = sorted(set(values))
    if not ordered:
        return []
    candidates = {ordered[0], ordered[-1] + 1.0}
    for value in ordered:
        candidates.add(value)
    for lower, upper in zip(ordered, ordered[1:]):
        candidates.add((lower + upper) / 2.0)
    return sorted(candidates)


def _better_at_target(
    candidate: tuple[float, float, float],
    incumbent: tuple[float, float, float],
) -> bool:
    """Prefer higher recall, then higher precision, then a lower threshold."""

    c_threshold, c_precision, c_recall = candidate
    i_threshold, i_precision, i_recall = incumbent
    return (c_recall, c_precision, -c_threshold) > (
        i_recall,
        i_precision,
        -i_threshold,
    )


def _better_unconstrained(
    candidate: tuple[float, float, float],
    incumbent: tuple[float, float, float],
) -> bool:
    """Fallback ranking when no threshold reaches the precision floor."""

    c_threshold, c_precision, c_recall = candidate
    i_threshold, i_precision, i_recall = incumbent
    return (c_precision, c_recall, -c_threshold) > (
        i_precision,
        i_recall,
        -i_threshold,
    )


def _ratio(numerator: int, denominator: int) -> float | None:
    if denominator <= 0:
        return None
    return round(numerator / denominator, 4)


def _bounded_note(value: object) -> str | None:
    if value is None:
        return None
    text = " ".join(str(value).split())
    if not text:
        return None
    if len(text) > MAX_NOTE_LENGTH:
        raise ValueError(f"note must not exceed {MAX_NOTE_LENGTH} characters")
    return text


def _prepare_directory(directory: Path) -> Path:
    resolved = directory.expanduser()
    if not resolved.is_absolute():
        resolved = Path.cwd() / resolved
    _assert_no_symlinks(resolved)
    resolved.mkdir(parents=True, exist_ok=True, mode=0o700)
    _assert_no_symlinks(resolved)
    if not resolved.is_dir():
        raise ValueError("benchmark cases path must be a directory")
    os.chmod(resolved, 0o700)
    return resolved


def _atomic_write_private(destination: Path, payload: str) -> None:
    temp_path = destination.with_name(f".{destination.name}.{uuid4().hex}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(temp_path, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, destination)
        os.chmod(destination, 0o600)
        _fsync_directory(destination.parent)
    finally:
        temp_path.unlink(missing_ok=True)
