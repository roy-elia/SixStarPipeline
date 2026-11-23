"""Replay recent vision-gate decisions through Claude Haiku, without side effects.

The media-analysis cache keeps verdicts, not the frames that produced them, and
source MP4s are deleted after analysis. So the replay rebuilds each input: it
takes recent candidates from the audit store (URL, analysed window, stored
Ollama verdict, and the human's approval decision), re-downloads each source
into a scratch directory, builds the same contact sheet the gate builds, and
asks Claude for a fresh verdict. Both verdicts go through the current gate
thresholds, so they are judged by the same rule.

Nothing is written to production caches: the source, preview and analysis
caches all point into the scratch directory, which is deleted at the end. Real
API spend is recorded in the spend ledger under one run id, as it should be.

    # free: list what would be replayed and the worst-case cost
    .venv/bin/python replay_vision.py --audit-dir RUNS/.alcaraz-attack-pipeline-audit

    # spends real money (cents): run only after the operator says so
    .venv/bin/python replay_vision.py --audit-dir ... --execute --output out.json

    # free: re-judge a saved --output under the current gate settings
    .venv/bin/python replay_vision.py --rescore out.json

    # add negative controls: sources the gate rejected, from a JSON list of
    # {"kind", "ollama_reason", "rejected_at", "source"}; their window is
    # chosen without vision, the way the pipeline mines one
    .venv/bin/python replay_vision.py --audit-dir ... --negatives negatives.json

The plan's worst case is a true ceiling: every item making all six requests the
single-window assessment can send, each with its largest prompt and image
count, priced the way the spend ledger reserves.

--output keeps, per item, both providers' final per-field assessments, every
raw Claude response (or the validation error it produced), and the stored probe
without its assessment, so --rescore can re-run the gate offline.

The audit sample is biased in a known way: the audit store holds the candidates
the Ollama gate accepted, so it measures how many of those Claude would reject,
and how many of those were clips a human approved. --negatives adds the other
side, though only as the Ollama gate judged it: no human has rejected a clip.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import shutil
import sys
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from config import Settings, get_settings
from models import SourceMediaAnalysis, SourceVideoAsset
from services.anthropic_key import redact_anthropic_keys
from services.api_spend import (
    IMAGE_TOKEN_CEILING,
    ledger_from_settings,
    set_current_run_id,
)

# Every Claude request one assessed window can make, in the order the service
# makes them: the main assessment, its second pass, then the payoff,
# creator-text, watermark and framing confirmations. Each label maps to the
# images it sends: "sheets" is the window's contact sheets, and the payoff
# check sends at most two images (its focused sheet, or the last two frames).
REQUESTS_PER_ITEM = (
    ("vision", "sheets"),
    ("vision", "sheets"),
    ("payoff", 2),
    ("creator-text", "sheets"),
    ("watermark", "sheets"),
    ("framing", "sheets"),
)
# Upper bound on one request's prompt text in UTF-8 bytes. The longest prompt,
# the main assessment with every optional wording and 1,000 four-byte
# characters of source text, measured 7,256 on 2026-10-17; a test holds every
# prompt to this bound.
PROMPT_BYTES_CEILING = 12_000
# A whole raw reply, redacted, is kept up to this many characters.
_RAW_REPLY_CHARS = 4_000

# Scores the gate thresholds or weighs into the combined quality score.
SCORE_FIELDS = (
    "video_quality_score",
    "action_score",
    "vertical_fit_score",
    "viral_moment_score",
)
# Booleans whose False (or True, for the text and watermark flags) rejects.
FLAG_FIELDS = (
    "tennis_court_visible",
    "active_point_visible",
    "multiple_players_visible",
    "shot_exchange_visible",
    "point_payoff_visible",
    "coherent_single_moment",
    "large_obstructive_text",
    "ranking_or_list_format",
    "persistent_decorative_text",
    "foreign_watermark_visible",
)
# Long enough to show what Claude wrote, short enough to keep the file readable.
_ERROR_INPUT_CHARS = 600


@dataclass(frozen=True)
class ReplayItem:
    thread_id: str
    source: SourceVideoAsset
    # None for a negative control: the rejection cache keeps the verdict, not
    # the analysis, so the replay rebuilds the window without vision.
    stored: SourceMediaAnalysis | None
    human_decision: str
    published: bool
    kind: str = "audit"
    recorded_reason: str | None = None

    @property
    def good_clip(self) -> bool:
        """A clip a human approved, or one that was published."""

        return self.human_decision == "approved" or self.published


@dataclass
class ReplayOutcome:
    thread_id: str
    video_url: str
    human_decision: str
    good_clip: bool
    ollama_passed: bool
    ollama_reason: str | None
    claude_passed: bool | None
    claude_reason: str | None
    claude_status: str
    ollama_quality_score: float | None = None
    claude_quality_score: float | None = None
    ollama_assessment: dict[str, Any] | None = None
    claude_assessment: dict[str, Any] | None = None
    # Every Claude vision request for this item, in order: its label and either
    # the parsed response before any reconciliation, or the error it raised.
    claude_calls: list[dict[str, Any]] = field(default_factory=list)
    error_detail: Any = None
    # The stored probe without its assessment, so --rescore can rebuild both.
    stored_analysis: dict[str, Any] | None = None
    # "audit" for a candidate from the audit store, "ollama_rejected" for a
    # negative control from the rejection cache.
    kind: str = "audit"
    # The whole raw reply behind a main-assessment ValidationError, redacted.
    error_reply: Any = None
    # Confirmations whose failure the service swallowed, by error code.
    confirmation_failures: list[str] = field(default_factory=list)


def collect_items(audit_dir: Path, limit: int) -> list[ReplayItem]:
    """Most recent audited candidates with a stored vision verdict, newest first."""

    states = sorted(
        (
            path
            for path in audit_dir.glob("*/latest_state.json")
            # The test suite writes to the same store under thread "local".
            if path.parent.name != "local" and not path.is_symlink()
        ),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    items: list[ReplayItem] = []
    seen: set[str] = set()
    for path in states:
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        decision = str(state.get("approval_status") or "pending")
        published = bool(state.get("published_urls"))
        for raw in state.get("scouted_videos") or []:
            analysis = (raw or {}).get("media_analysis") or {}
            if not analysis.get("visual_assessment"):
                continue
            try:
                source = SourceVideoAsset.model_validate(raw)
                stored = SourceMediaAnalysis.model_validate(analysis)
            except ValueError:
                continue
            key = str(source.video_url)
            if key in seen:
                continue
            seen.add(key)
            items.append(
                ReplayItem(path.parent.name, source, stored, decision, published)
            )
            if len(items) >= limit:
                return items
    return items


def replay_settings(base: Settings, scratch: Path, ledger_path: Path) -> Settings:
    return base.model_copy(
        update={
            "source_vision_provider": "anthropic",
            "source_vision_enabled": True,
            "source_cache_dir": scratch / "sources",
            "source_preview_cache_dir": scratch / "previews",
            "source_analysis_cache_enabled": False,
            "source_analysis_cache_dir": scratch / "analysis",
            "anthropic_spend_ledger_path": ledger_path,
        }
    )


def load_negatives(path: Path) -> list[ReplayItem]:
    """Negative controls written by the operator: sources a gate rejected."""

    # model_dump(mode="json") writes the computed fields, which do not load back.
    computed = set(SourceVideoAsset.model_computed_fields)
    items: list[ReplayItem] = []
    for raw in json.loads(path.read_text(encoding="utf-8")):
        source = {key: value for key, value in raw["source"].items() if key not in computed}
        items.append(
            ReplayItem(
                thread_id="negative",
                source=SourceVideoAsset.model_validate(source),
                stored=None,
                human_decision="none",
                published=False,
                kind=str(raw["kind"]),
                recorded_reason=str(raw["ollama_reason"]),
            )
        )
    return items


def assessment_frame_count(settings: Settings) -> int:
    """Frames Claude sees per window under these settings."""

    return settings.anthropic_vision_frame_count or settings.source_vision_frame_count


def request_plan(settings: Settings) -> list[tuple[str, int]]:
    """Each request one item can make, with the images it sends."""

    sheets = math.ceil(assessment_frame_count(settings) / 4)
    return [
        (label, sheets if images == "sheets" else int(images))
        for label, images in REQUESTS_PER_ITEM
    ]


def request_ceiling_usd(settings: Settings, label: str, image_count: int) -> Decimal:
    """The most the ledger can reserve for one request of this kind."""

    import anthropic

    from services.anthropic_llm import estimate_structured_request

    content: list[dict[str, Any]] = [
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": ""}}
        for _ in range(image_count)
    ]
    content.append({"type": "text", "text": "x" * PROMPT_BYTES_CEILING})
    return estimate_structured_request(
        model=settings.anthropic_vision_model,
        max_tokens=settings.anthropic_vision_max_tokens,
        system=None,
        user_content=content,
        output_schema=anthropic.transform_schema(_response_model(label)),
        cache_ttl=None,
    ).cost_usd


def item_ceiling_usd(settings: Settings) -> Decimal:
    return sum(
        (request_ceiling_usd(settings, label, images) for label, images in request_plan(settings)),
        Decimal("0"),
    )


def worst_case_usd(settings: Settings, count: int) -> Decimal:
    """A true ceiling: every item making every request it can, each at its maximum."""

    return item_ceiling_usd(settings) * count


def _response_model(label: str) -> type[Any]:
    from models import SourceVisualAssessment
    from services.media_analysis import (
        CreatorTextConfirmation,
        FramingConfirmation,
        PointPayoffConfirmation,
        WatermarkConfirmation,
    )

    return {
        "vision": SourceVisualAssessment,
        "payoff": PointPayoffConfirmation,
        "creator-text": CreatorTextConfirmation,
        "watermark": WatermarkConfirmation,
        "framing": FramingConfirmation,
    }[label]


async def replay(items: list[ReplayItem], settings: Settings) -> list[ReplayOutcome]:
    # Imported here so a plan-only run never constructs the analysis service.
    from services import anthropic_llm
    from services.downloader import SourceDownloadService
    from services.media_analysis import (
        SourceMediaAnalysisService,
        VisionAssessmentUnavailable,
        VisionRefusal,
    )

    outcomes: list[ReplayOutcome] = []
    downloader = SourceDownloadService(settings=settings)
    service = SourceMediaAnalysisService(settings=settings, downloader=downloader)
    # Negative controls have no stored window; this one picks it the way the
    # pipeline does, from motion, audio and cuts, without asking any model.
    prober = SourceMediaAnalysisService(
        settings=settings.model_copy(
            update={
                "source_vision_enabled": False,
                "source_vision_required": False,
                "source_vision_admit_edit_formats": False,
            }
        ),
        downloader=downloader,
    )
    calls: list[dict[str, Any]] = []
    last_reply: dict[str, Any] = {}
    service._request_structured_vision = _recording(  # type: ignore[method-assign]
        service._request_structured_vision, calls, last_reply
    )
    real_call = anthropic_llm.call_claude_structured
    anthropic_llm.call_claude_structured = _capturing(real_call, last_reply)
    try:
        for item in items:
            calls.clear()
            service.drain_confirmation_failures()
            outcome: ReplayOutcome | None = None
            try:
                path = await downloader.download_to_cache(item.source)
                stored = item.stored
                if stored is None:
                    stored = await prober.analyze_file(path, item.source)
                outcome = _outcome(item, stored, service)
                assessment = await service._assess_with_local_vision(
                    path=path,
                    source=item.source,
                    start_time=stored.recommended_start_time,
                    end_time=stored.recommended_end_time,
                )
                replayed = stored.model_copy(update={"visual_assessment": assessment})
                outcome.claude_reason = service._rejection_reason(replayed)
                outcome.claude_passed = outcome.claude_reason is None
                outcome.claude_assessment = assessment.model_dump(mode="json")
                outcome.claude_quality_score = replayed.quality_score
            except VisionRefusal as exc:
                outcome = outcome or _outcome(item, item.stored, service)
                outcome.claude_status = "refused"
                outcome.claude_passed, outcome.claude_reason = False, str(exc)
            except VisionAssessmentUnavailable as exc:
                outcome = outcome or _outcome(item, item.stored, service)
                outcome.claude_status = f"unavailable:{exc.reason}"
                outcome.error_detail = str(exc)
                if exc.stops_cycle:
                    _finish(outcome, calls, service)
                    outcomes.append(outcome)
                    break
            except Exception as exc:  # noqa: BLE001 - one bad source must not stop the replay
                outcome = outcome or _outcome(item, item.stored, service)
                outcome.claude_status = f"error:{type(exc).__name__}"
                outcome.error_detail = error_detail(exc)
                if calls and "error" in calls[-1]:
                    outcome.error_reply = calls[-1].get("reply")
            _finish(outcome, calls, service)
            outcomes.append(outcome)
    finally:
        anthropic_llm.call_claude_structured = real_call
        await service.aclose()
        await prober.aclose()
        await downloader.aclose()
    return outcomes


def _finish(outcome: ReplayOutcome, calls: list[dict[str, Any]], service: Any) -> None:
    outcome.claude_calls = list(calls)
    outcome.confirmation_failures = service.drain_confirmation_failures()


def _capturing(call: Any, last_reply: dict[str, Any]) -> Any:
    """Wrap the Claude call so the reply is kept before the model validates it."""

    async def captured(**kwargs: Any) -> Any:
        result = await call(**kwargs)
        last_reply["reply"] = result.parsed
        return result

    return captured


def _recording(request: Any, calls: list[dict[str, Any]], last_reply: dict[str, Any]) -> Any:
    """Wrap the service's one vision round-trip so each raw reply is kept.

    The final assessment has been through reconciliation and the focused
    confirmations; the raw replies show what Claude itself said. Confirmation
    failures are swallowed by the service, so this is the only place they show
    in full. A reply that failed validation is kept whole, redacted and bounded.
    """

    async def recorded(model: Any, **kwargs: Any) -> Any:
        label = kwargs.get("response_label")
        last_reply.clear()
        try:
            result = await request(model, **kwargs)
        except Exception as exc:
            entry: dict[str, Any] = {"label": label, "error": error_detail(exc)}
            if "reply" in last_reply:
                entry["reply"] = bounded_reply(last_reply["reply"])
            calls.append(entry)
            raise
        calls.append({"label": label, "response": bounded_reply(result.model_dump(mode="json"))})
        return result

    return recorded


def bounded_reply(value: Any) -> Any:
    """A stored reply: any API key redacted, structure kept when it fits."""

    text = redact_anthropic_keys(json.dumps(value, default=str, ensure_ascii=False))
    if len(text) <= _RAW_REPLY_CHARS:
        return json.loads(text)
    return text[:_RAW_REPLY_CHARS]


def error_detail(exc: BaseException) -> Any:
    """JSON-safe description of a failure; per-field errors for a ValidationError."""

    from pydantic import ValidationError

    if isinstance(exc, ValidationError):
        details = []
        for error in exc.errors(include_url=False, include_context=False):
            raw = error.get("input")
            text = raw if isinstance(raw, str) else json.dumps(raw, default=str)
            details.append(
                {
                    "type": error.get("type"),
                    "loc": [str(part) for part in error.get("loc", ())],
                    "msg": error.get("msg"),
                    "input": text[:_ERROR_INPUT_CHARS],
                    "input_length": len(text),
                }
            )
        return details
    return f"{type(exc).__name__}: {exc}"[:_ERROR_INPUT_CHARS]


def _outcome(
    item: ReplayItem,
    stored: SourceMediaAnalysis | None,
    service: Any,
) -> ReplayOutcome:
    """The Ollama side of one item; the Claude side is filled in by the replay."""

    if item.stored is not None:
        ollama_reason = service._rejection_reason(item.stored)
    else:
        # A negative control: the verdict the gate recorded when it rejected it.
        ollama_reason = item.recorded_reason
    assessed = item.stored
    return ReplayOutcome(
        thread_id=item.thread_id,
        video_url=str(item.source.video_url),
        human_decision=item.human_decision,
        good_clip=item.good_clip,
        ollama_passed=ollama_reason is None,
        ollama_reason=ollama_reason,
        claude_passed=None,
        claude_reason=None,
        claude_status="assessed",
        ollama_quality_score=assessed.quality_score if assessed is not None else None,
        ollama_assessment=(
            assessed.visual_assessment.model_dump(mode="json")
            if assessed is not None and assessed.visual_assessment is not None
            else None
        ),
        stored_analysis=(
            stored.model_dump(mode="json", exclude={"visual_assessment", "quality_score"})
            if stored is not None
            else None
        ),
        kind=item.kind,
    )


def rescore(outcomes: list[ReplayOutcome], settings: Settings) -> list[ReplayOutcome]:
    """Re-judge saved assessments under ``settings`` without any request.

    Each assessment is judged as its own provider's gate would judge it, so
    provider-specific thresholds apply to the right side.
    """

    from services.media_analysis import SourceMediaAnalysisService

    rejudged: list[ReplayOutcome] = []
    with tempfile.TemporaryDirectory(prefix="vision-rescore-") as scratch:
        base = replay_settings(settings, Path(scratch), Path(scratch) / "ledger.sqlite")
        gates = {
            provider: SourceMediaAnalysisService(
                settings=base.model_copy(update={"source_vision_provider": provider})
            )
            for provider in ("ollama", "anthropic")
        }
        try:
            for outcome in outcomes:
                if outcome.stored_analysis is None:
                    rejudged.append(outcome)
                    continue
                updated = ReplayOutcome(**asdict(outcome))
                for provider, assessment in (
                    ("ollama", outcome.ollama_assessment),
                    ("anthropic", outcome.claude_assessment),
                ):
                    if assessment is None:
                        continue
                    analysis = SourceMediaAnalysis.model_validate(
                        {**outcome.stored_analysis, "visual_assessment": assessment}
                    )
                    reason = gates[provider]._rejection_reason(analysis)
                    if provider == "ollama":
                        updated.ollama_reason = reason
                        updated.ollama_passed = reason is None
                        updated.ollama_quality_score = analysis.quality_score
                    else:
                        updated.claude_reason = reason
                        updated.claude_passed = reason is None
                        updated.claude_quality_score = analysis.quality_score
                rejudged.append(updated)
        finally:
            for gate in gates.values():
                asyncio.run(gate.aclose())
    return rejudged


def compare_fields(outcomes: list[ReplayOutcome]) -> dict[str, Any]:
    """Where the two providers' assessments differ, over items both assessed."""

    paired = [
        item
        for item in outcomes
        if item.ollama_assessment is not None and item.claude_assessment is not None
    ]
    if not paired:
        return {"paired": 0}

    def mean(values: list[float]) -> float:
        return round(sum(values) / len(values), 2)

    scores = {
        name: {
            "ollama_mean": mean([item.ollama_assessment[name] for item in paired]),
            "claude_mean": mean([item.claude_assessment[name] for item in paired]),
        }
        for name in SCORE_FIELDS
    }
    flags = {
        name: {
            "ollama_true": sum(bool(item.ollama_assessment[name]) for item in paired),
            "claude_true": sum(bool(item.claude_assessment[name]) for item in paired),
        }
        for name in FLAG_FIELDS
    }
    quality = {
        "ollama_mean": mean([item.ollama_quality_score or 0.0 for item in paired]),
        "claude_mean": mean([item.claude_quality_score or 0.0 for item in paired]),
    }
    return {
        "paired": len(paired),
        "scores": scores,
        "flags": flags,
        "quality_score": quality,
    }


def summarise(outcomes: list[ReplayOutcome], usage: dict[str, Any]) -> dict[str, Any]:
    assessed = [item for item in outcomes if item.claude_passed is not None]
    agree = sum(item.claude_passed == item.ollama_passed for item in assessed)
    return {
        "items": len(outcomes),
        "assessed": len(assessed),
        "agreement": f"{agree}/{len(assessed)}",
        "ollama_rejected": sum(not item.ollama_passed for item in assessed),
        "claude_rejected": sum(not item.claude_passed for item in assessed),
        "good_clips": sum(item.good_clip for item in assessed),
        "good_clips_rejected_by_ollama": sum(
            item.good_clip and not item.ollama_passed for item in assessed
        ),
        "good_clips_rejected_by_claude": sum(
            item.good_clip and not item.claude_passed for item in assessed
        ),
        "negatives": sum(item.kind != "audit" for item in assessed),
        "negatives_accepted_by_claude": sum(
            item.kind != "audit" and bool(item.claude_passed) for item in assessed
        ),
        "confirmation_failures": _count(
            note for item in outcomes for note in item.confirmation_failures
        ),
        "refusals": sum(item.claude_status == "refused" for item in outcomes),
        "not_assessed": [
            item.claude_status for item in outcomes if item.claude_passed is None
        ],
        "claude_reasons": _count(item.claude_reason for item in assessed),
        "fields": compare_fields(outcomes),
        "usage": usage,
    }


def _count(reasons: Any) -> dict[str, int]:
    counts: dict[str, int] = {}
    for reason in reasons:
        if reason is not None:
            counts[reason] = counts.get(reason, 0) + 1
    return dict(sorted(counts.items(), key=lambda pair: -pair[1]))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--audit-dir", type=Path)
    parser.add_argument(
        "--rescore",
        type=Path,
        help="Re-judge a saved --output under the current settings; no requests.",
    )
    parser.add_argument("--limit", type=int, default=30)
    parser.add_argument(
        "--negatives",
        type=Path,
        help="JSON list of rejected sources to replay as negative controls.",
    )
    parser.add_argument(
        "--spend-ledger",
        type=Path,
        help="Spend ledger to charge (default: ANTHROPIC_SPEND_LEDGER_PATH).",
    )
    parser.add_argument("--execute", action="store_true", help="Spend real money.")
    parser.add_argument("--output", type=Path, help="Write per-item results here.")
    args = parser.parse_args(argv)

    base = get_settings()
    if args.rescore is not None:
        saved = json.loads(args.rescore.read_text(encoding="utf-8"))
        outcomes = rescore([ReplayOutcome(**item) for item in saved], base)
        if args.output is not None:
            _write_outcomes(args.output, outcomes)
        print(json.dumps({"rescored": str(args.rescore), **summarise(outcomes, {})}, indent=2))
        return 0
    if args.audit_dir is None:
        parser.error("--audit-dir is required unless --rescore is given")
    items = collect_items(args.audit_dir.expanduser(), args.limit)
    if args.negatives is not None:
        items += load_negatives(args.negatives.expanduser())
    ledger_path = (args.spend_ledger or base.anthropic_spend_ledger_path).expanduser()
    plan = {
        "items": len(items),
        "good_clips": sum(item.good_clip for item in items),
        "negatives": sum(item.kind != "audit" for item in items),
        "model": base.anthropic_vision_model,
        "effort": base.anthropic_vision_effort,
        "frames_per_window": assessment_frame_count(base),
        "requests_per_item": [
            {"label": label, "images": images} for label, images in request_plan(base)
        ],
        "image_token_ceiling": IMAGE_TOKEN_CEILING,
        "per_item_ceiling_usd": format(item_ceiling_usd(base), "f"),
        "worst_case_usd": format(worst_case_usd(base, len(items)), "f"),
        "spend_ledger": str(ledger_path),
        "claude_only_settings": {
            "anthropic_vision_frame_count": base.anthropic_vision_frame_count,
            "anthropic_vision_reassess_only_when_contradicted": (
                base.anthropic_vision_reassess_only_when_contradicted
            ),
            "anthropic_vision_contact_sheet_wording": (
                base.anthropic_vision_contact_sheet_wording
            ),
        },
        "source_vision_admit_edit_formats": base.source_vision_admit_edit_formats,
    }
    if not args.execute:
        print(json.dumps({"plan_only": True, **plan}, indent=2))
        return 0

    run_id = f"vision-replay-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
    set_current_run_id(run_id)
    scratch = Path(tempfile.mkdtemp(prefix="vision-replay-"))
    try:
        settings = replay_settings(base, scratch, ledger_path)
        outcomes = asyncio.run(replay(items, settings))
        usage = ledger_from_settings(settings).run_summary(run_id)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    report = {"run_id": run_id, **plan, **summarise(outcomes, usage)}
    if args.output is not None:
        _write_outcomes(args.output, outcomes)
    print(json.dumps(report, indent=2))
    return 0


def _write_outcomes(path: Path, outcomes: list[ReplayOutcome]) -> None:
    path.write_text(
        json.dumps([asdict(item) for item in outcomes], indent=2), encoding="utf-8"
    )


if __name__ == "__main__":
    sys.exit(main())
