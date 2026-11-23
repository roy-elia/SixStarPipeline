"""Private, typed storage for Telegram video-review feedback."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Iterator, Literal, Mapping
from urllib.parse import urlsplit, urlunsplit

from pydantic import Field, field_validator, model_validator

from config import Settings, get_settings
from services.watermark_quality import watermark_repair_backend_allowed
from models import (
    MAX_FEEDBACK_CATEGORIES,
    MAX_FEEDBACK_TEXT_LENGTH,
    Platform,
    SourceVideoAsset,
    StrictSchema,
)
from services.checkpoint_security import (
    dedicated_storage_path,
    ensure_dedicated_storage_directory,
    migrate_legacy_sqlite,
    secure_private_file,
)
from services.source_quality import source_content_score


#: Stored schema stamp. The reason column is additive and detected by name,
#: so adding it did not bump this: still-running version-1 readers and any
#: rollback must keep opening the file. 2 is accepted and healed back to 1 -
#: a partial 2026-08 deploy stamped production with it.
SCHEMA_VERSION = 1

_BEARER_PATTERN = re.compile(r"(?i)\bBearer\s+[^\s,;]+")
_TELEGRAM_TOKEN_PATTERN = re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{20,}\b")
_KNOWN_TOKEN_PATTERN = re.compile(
    r"\b(?:sk-(?:ant-|proj-)?|ghp_|github_pat_|xox[baprs]-|AIza)"
    r"[A-Za-z0-9_-]{8,}\b"
)
_SECRET_ASSIGNMENT_PATTERN = re.compile(
    r"(?i)\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|password|secret)"
    r"\s*[:=]\s*[^\s,;]+"
)
_URL_PATTERN = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
_WATERMARK_INTERVAL_PATTERN = re.compile(
    r"\b(?P<start>\d{1,3})(?:\s*seconds?)?\s*"
    r"(?:-|to|through)\s*(?P<end>\d{1,3})(?:\s*seconds?)?\b",
    re.IGNORECASE,
)


class FeedbackCategory(str, Enum):
    """Stable quality categories learned from free-form reviewer text."""

    BORING_SOURCE = "boring_source"
    NO_TENNIS_ACTION = "no_tennis_action"
    WEAK_MOMENT = "weak_moment"
    BAD_CROP = "bad_crop"
    SQUISHED_VIDEO = "squished_video"
    TEXT_OBSTRUCTS_ACTION = "text_obstructs_action"
    TEXT_STYLE = "text_style"
    TEXT_TOO_LONG = "text_too_long"
    WEAK_HOOK = "weak_hook"
    BAD_METADATA = "bad_metadata"
    POOR_AUDIO = "poor_audio"
    SOURCE_WATERMARK = "source_watermark"
    TOO_LONG = "too_long"
    TOO_SHORT = "too_short"
    NEEDS_MEANINGFUL_EDIT = "needs_meaningful_edit"
    AEP_STYLE_MISMATCH = "aep_style_mismatch"
    OTHER = "other"


class TelegramReviewOutcome(StrictSchema):
    """Terminal Telegram review decision with optional quality feedback."""

    approved: bool = Field(
        ...,
        description="Explicit decision made with the Telegram Approve or Reject button.",
    )
    feedback_text: str | None = Field(
        default=None,
        max_length=MAX_FEEDBACK_TEXT_LENGTH,
        description="Sanitized reviewer feedback tied to the reviewed Telegram message.",
    )
    categories: list[FeedbackCategory] = Field(
        default_factory=list,
        max_length=MAX_FEEDBACK_CATEGORIES,
        description="Deterministic quality categories extracted from the feedback.",
    )
    reason: FeedbackCategory | None = Field(
        default=None,
        description=(
            "Reason the reviewer selected when rejecting. Authoritative over "
            "anything classify_feedback infers from the accompanying text: the "
            "reviewer knows why they rejected, and a misread reason spends a "
            "render repairing something nobody complained about."
        ),
    )

    @field_validator("feedback_text", mode="before")
    @classmethod
    def sanitize_optional_feedback(cls, value: object) -> object:
        if value is None:
            return None
        sanitized = sanitize_feedback_text(str(value))
        return sanitized or None

    @field_validator("categories")
    @classmethod
    def deduplicate_categories(
        cls,
        value: list[FeedbackCategory],
    ) -> list[FeedbackCategory]:
        return list(dict.fromkeys(value))

class ReviewerFeedback(StrictSchema):
    """Persisted human review associated with one rendered pipeline asset."""

    thread_id: str = Field(..., min_length=1, max_length=200)
    render_id: str = Field(..., min_length=1, max_length=200)
    content_sha256: str = Field(..., pattern=r"^[0-9a-f]{64}$")
    approved: bool
    feedback_text: str | None = Field(default=None, max_length=MAX_FEEDBACK_TEXT_LENGTH)
    categories: list[FeedbackCategory] = Field(
        default_factory=list, max_length=MAX_FEEDBACK_CATEGORIES
    )
    reason: FeedbackCategory | None = Field(
        default=None,
        description=(
            "Reason the reviewer picked when rejecting, kept in its own column. "
            "`categories` is a derived read view that refresh_classifications "
            "rebuilds from prose, so a reason stored only there does not "
            "survive the next store construction."
        ),
    )
    source_platform: Platform
    destination_platform: Platform
    origin_account: str | None = Field(default=None, max_length=200)
    source_id: str | None = Field(default=None, max_length=300)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    @field_validator("feedback_text", mode="before")
    @classmethod
    def sanitize_persisted_feedback(cls, value: object) -> object:
        if value is None:
            return None
        sanitized = sanitize_feedback_text(str(value))
        return sanitized or None

    @field_validator("origin_account", "source_id", mode="before")
    @classmethod
    def sanitize_context(cls, value: object) -> object:
        if value is None:
            return None
        sanitized = sanitize_feedback_text(str(value), max_length=300)
        return sanitized or None

    @field_validator("categories")
    @classmethod
    def deduplicate_persisted_categories(
        cls,
        value: list[FeedbackCategory],
    ) -> list[FeedbackCategory]:
        return list(dict.fromkeys(value))

    @model_validator(mode="after")
    def validate_review(self) -> "ReviewerFeedback":
        if self.created_at.tzinfo is None:
            raise ValueError("created_at must include a timezone")
        return self


class CreativePreferenceProfile(StrictSchema):
    """Bounded prompt-conditioning signals learned from review decisions."""

    reviewed_count: int = Field(..., ge=0)
    approved_count: int = Field(..., ge=0)
    rejected_count: int = Field(..., ge=0)
    approval_rate: float | None = Field(default=None, ge=0, le=1)
    target_duration_seconds: float = Field(
        default=36.0,
        ge=30.0,
        le=45.0,
    )
    typography_mode: Literal["minimal_action_safe", "letterbox_only"] = (
        "minimal_action_safe"
    )
    max_overlay_seconds: float = Field(default=1.25, ge=0.5, le=1.5)
    payoff_replay_preferred: bool = False
    instructions: list[str] = Field(default_factory=list, max_length=8)


_CATEGORY_PATTERNS: tuple[tuple[FeedbackCategory, tuple[str, ...]], ...] = (
    (
        FeedbackCategory.BORING_SOURCE,
        (
            r"\bboring\b",
            r"nothing interesting",
            r"not interesting",
            r"no payoff",
            r"nothing happens",
        ),
    ),
    (
        FeedbackCategory.NO_TENNIS_ACTION,
        (
            r"no (?:rally|point|match|shot|tennis action)",
            r"without (?:a )?(?:rally|point|match|shot)",
            r"not (?:a )?(?:rally|point|match|shot)",
            r"no active play",
        ),
    ),
    (
        FeedbackCategory.WEAK_MOMENT,
        (
            r"won'?t go viral",
            r"not viral",
            r"weak moment",
            r"bad moment",
            r"low quality (?:clip|content)",
            r"not (?:good|high)(?: enough)? quality",
            r"poor quality (?:edit|video|clip|content)",
        ),
    ),
    (
        FeedbackCategory.BAD_CROP,
        (
            r"\bcrop(?:ped|ping)?\b",
            r"\bzoom(?:ed|ing)?(?: in)?\b",
            r"cuts? off",
            r"black bars?",
            r"doesn'?t fit",
            r"aspect ratio",
        ),
    ),
    (
        FeedbackCategory.SQUISHED_VIDEO,
        (
            r"\bsquish(?:ed)?\b",
            r"\bstretch(?:ed)?\b",
            r"\bdistort(?:ed|ion)?\b",
            r"wrong proportions?",
        ),
    ),
    (
        FeedbackCategory.TEXT_OBSTRUCTS_ACTION,
        (
            r"text (?:covers?|blocks?|obstructs?)",
            r"(?:covers?|blocks?|obstructs?) (?:the )?(?:shot|shots|point|action|player|players)",
            r"text (?:is )?in the way",
        ),
    ),
    (
        FeedbackCategory.TEXT_STYLE,
        (
            r"\btacky\b",
            r"bad (?:text|font|colour|color|design)",
            r"ugly (?:text|font|colour|color|design)",
            r"font (?:looks?|is)",
            r"colou?rs? (?:look|are)",
        ),
    ),
    (
        FeedbackCategory.TEXT_TOO_LONG,
        (
            r"text (?:stays?|lasts?) (?:on screen )?too long",
            r"titles? (?:stays?|lasts?) (?:on (?:the )?screen )?too long",
            r"overlay (?:stays?|lasts?) too long",
        ),
    ),
    (
        FeedbackCategory.WEAK_HOOK,
        (r"weak hook", r"bad hook", r"hook (?:isn'?t|is not)"),
    ),
    (
        FeedbackCategory.BAD_METADATA,
        (
            r"bad (?:title|caption|hashtag|metadata)",
            r"(?:title|caption|hashtag|metadata) (?:is |looks? )?bad",
            r"title (?:isn'?t|is not)",
            r"caption (?:isn'?t|is not)",
            r"irrelevant (?:title|caption|hashtag)",
        ),
    ),
    (
        FeedbackCategory.POOR_AUDIO,
        (
            r"bad audio",
            r"poor audio",
            r"no sound",
            r"too (?:quiet|loud)",
            r"audio (?:is )?(?:broken|distorted)",
        ),
    ),
    (
        FeedbackCategory.SOURCE_WATERMARK,
        (
            r"\bwater\s*mark(?:ed|ing|s)?\b",
            r"\bwaterma(?:rk|kr)(?:ed|ing|s)?\b",
            r"creator (?:logo|handle|branding)",
            r"(?:logo|handle|branding) (?:pops?|appears?|shows?) up",
        ),
    ),
    (
        FeedbackCategory.TOO_LONG,
        (r"video (?:is )?too long", r"clip (?:is )?too long", r"shorten (?:the )?video"),
    ),
    (
        FeedbackCategory.TOO_SHORT,
        (
            r"video (?:is )?too short",
            r"clip (?:is )?too short",
            r"needs? to be longer",
            r"(?:make|making) (?:it|the video|the clip) longer",
        ),
    ),
    (
        FeedbackCategory.NEEDS_MEANINGFUL_EDIT,
        (
            r"\bneeds? (?:some |more )?edits?\b",
            r"\bneeds? (?:to be )?edited\b",
            r"\bneeds? (?:some |more )?editing\b",
            r"\bgood raw clip\b",
            r"\braw (?:video|footage|clip)\b.*\bedit",
            r"\badd (?:some )?(?:edits?|editing|replay|commentary|context)\b",
        ),
    ),
    (
        FeedbackCategory.AEP_STYLE_MISMATCH,
        (
            r"\b(?:sinner|alcaraz)[ ._-]?aep\b",
            r"\baep[- ](?:style|inspired)\b",
            r"\bedit(?:s|ing)? (?:must|should|needs? to) (?:be |look )?(?:the )?same as\b",
            r"\bnot (?:the )?(?:kind|type|style) of edit\b",
            r"\bdoesn'?t match (?:my|the) (?:edit|editing) style\b",
        ),
    ),
)

_PREFERENCE_RULES: tuple[tuple[frozenset[FeedbackCategory], str], ...] = (
    (
        frozenset(
            {
                FeedbackCategory.BORING_SOURCE,
                FeedbackCategory.NO_TENNIS_ACTION,
                FeedbackCategory.WEAK_MOMENT,
            }
        ),
        "Prefer a complete active tennis point or rally with a visible payoff; reject idle footage, interviews, and generic montages.",
    ),
    (
        frozenset({FeedbackCategory.BAD_CROP, FeedbackCategory.SQUISHED_VIDEO}),
        "Preserve the source geometry on a 9:16 canvas with contain/letterbox framing; never stretch or crop court action to fill the screen.",
    ),
    (
        frozenset(
            {
                FeedbackCategory.TEXT_OBSTRUCTS_ACTION,
                FeedbackCategory.TEXT_STYLE,
                FeedbackCategory.TEXT_TOO_LONG,
            }
        ),
        "Keep burned-in text off the match footage; any unavoidable label must be brief, restrained, and outside the action-safe area.",
    ),
    (
        frozenset({FeedbackCategory.WEAK_HOOK}),
        "Use a specific grounded hook naming the visible player action, with no generic hype or invented context.",
    ),
    (
        frozenset({FeedbackCategory.BAD_METADATA}),
        "Keep titles and captions concise, grounded in the visible moment, and free of unsupported claims or unrelated hashtags.",
    ),
    (
        frozenset({FeedbackCategory.POOR_AUDIO}),
        "Prefer sources with clear match audio and preserve intelligible, undistorted sound in the final edit.",
    ),
    (
        frozenset({FeedbackCategory.SOURCE_WATERMARK}),
        "When source footage contains any creator, repost-app, TikTok, or YouTube watermark, including a brief transient mark, substitute a clean metadata-matched copy from a reviewed official or licensed source. Never remove, crop out, cover, or obscure another creator's branding.",
    ),
    (
        frozenset({FeedbackCategory.TOO_LONG}),
        "Favor the shortest complete story inside the allowed render-duration boundary.",
    ),
    (
        frozenset({FeedbackCategory.TOO_SHORT}),
        "Preserve enough lead-in and payoff for the tennis moment to feel complete.",
    ),
    (
        frozenset({FeedbackCategory.NEEDS_MEANINGFUL_EDIT}),
        "Add a restrained editorial structure using only quality-approved footage: preserve the full point, add one short payoff replay, and place brief grounded context only in available letterbox space. This improves the edit but never substitutes for reuse permission.",
    ),
    (
        frozenset({FeedbackCategory.AEP_STYLE_MISMATCH}),
        "Use an original high-retention tennis edit grammar informed by successful AEP videos: a brief narrative setup, the complete point, sparse grounded labels, source-audio-synced emphasis, and a clear reaction or payoff. Do not copy another channel's branding or assets.",
    ),
)


def sanitize_feedback_text(
    value: str,
    *,
    max_length: int = MAX_FEEDBACK_TEXT_LENGTH,
) -> str:
    """Normalize feedback and redact common credentials and URL query strings."""

    sanitized = "".join(
        character if character in "\n\t" or ord(character) >= 32 else " "
        for character in value
    )
    sanitized = _BEARER_PATTERN.sub("Bearer [redacted]", sanitized)
    sanitized = _TELEGRAM_TOKEN_PATTERN.sub("[redacted-token]", sanitized)
    sanitized = _KNOWN_TOKEN_PATTERN.sub("[redacted-token]", sanitized)
    sanitized = _SECRET_ASSIGNMENT_PATTERN.sub("[redacted-secret]", sanitized)
    sanitized = _URL_PATTERN.sub(_sanitize_url_match, sanitized)
    sanitized = " ".join(sanitized.split())
    return sanitized[:max_length].strip()


def _merge_categories(
    *,
    reason: FeedbackCategory | None,
    explicit: list[FeedbackCategory],
    classified: list[FeedbackCategory],
) -> list[FeedbackCategory]:
    """Build the derived category view, reason first.

    Three sources, in descending authority: the reason the reviewer picked, any
    category a caller settled deliberately, and whatever the classifier read in
    the prose. Ordering matters beyond tidiness - the first category is the one
    a revision is planned against, so it has to be the one the reviewer named
    rather than whichever word the classifier happened to match.
    """

    merged: list[FeedbackCategory] = []
    for category in (reason, *explicit, *classified):
        if category is not None and category not in merged:
            merged.append(category)
    return merged[:MAX_FEEDBACK_CATEGORIES]


def _parse_stored_reason(value: object) -> FeedbackCategory | None:
    """The stored reason, or None when the column holds nothing usable.

    Tolerant on purpose: this runs inside every store construction, so one
    unrecognised value (an older vocabulary, a hand edit, an unvalidated
    writer) must degrade to "no reason", not make the store unconstructible.
    """

    if not value:
        return None
    try:
        return FeedbackCategory(str(value))
    except ValueError:
        return None


def classify_feedback(value: str) -> list[FeedbackCategory]:
    """Classify free-form feedback with deterministic, non-executable rules."""

    normalized = sanitize_feedback_text(value).casefold()
    categories = [
        category
        for category, patterns in _CATEGORY_PATTERNS
        if any(re.search(pattern, normalized) for pattern in patterns)
    ]
    return categories or [FeedbackCategory.OTHER]


def extract_feedback_watermark_intervals(
    value: str,
) -> tuple[tuple[float, float], ...]:
    """Extract bounded rendered-timeline intervals from reviewer prose."""

    sanitized = sanitize_feedback_text(value)
    intervals: list[tuple[float, float]] = []
    for match in _WATERMARK_INTERVAL_PATTERN.finditer(sanitized):
        start = float(match.group("start"))
        end = float(match.group("end"))
        if start < 0 or end <= start or end > 180 or end - start > 30:
            continue
        interval = (start, end)
        if interval not in intervals:
            intervals.append(interval)
    return tuple(intervals[:4])


def learned_preference_instructions(
    settings: Settings | None = None,
    *,
    destination_platform: Platform | None = None,
) -> tuple[str, ...]:
    """Return fixed prompt rules activated by prior feedback categories."""

    counts = load_rejected_feedback_reason_counts(settings)
    active = {category for category, count in counts.items() if count > 0}
    category_rules = tuple(
        instruction
        for categories, instruction in _PREFERENCE_RULES
        if categories & active
    )
    profile = load_creative_preference_profile(
        settings,
        destination_platform=destination_platform,
    )
    return tuple(dict.fromkeys((*category_rules, *profile.instructions)))


def load_creative_preference_profile(
    settings: Settings | None = None,
    *,
    destination_platform: Platform | None = None,
) -> CreativePreferenceProfile:
    """Load decision-aware creative guidance without exposing reviewer prose."""

    resolved = settings or get_settings()
    requested = _absolute_path(resolved.reviewer_feedback_path)
    protected = dedicated_storage_path(requested, "feedback")
    if not os.path.lexists(requested) and not os.path.lexists(protected):
        return CreativePreferenceProfile(
            reviewed_count=0,
            approved_count=0,
            rejected_count=0,
        )
    return FeedbackStore.from_settings(resolved).creative_preference_profile(
        destination_platform=destination_platform,
    )


def load_feedback_category_counts(
    settings: Settings | None = None,
) -> Counter[FeedbackCategory]:
    """Read aggregate categories without creating storage on untouched installs."""

    resolved = settings or get_settings()
    requested = _absolute_path(resolved.reviewer_feedback_path)
    protected = dedicated_storage_path(requested, "feedback")
    if not os.path.lexists(requested) and not os.path.lexists(protected):
        return Counter()
    return FeedbackStore.from_settings(resolved).category_counts()


def load_rejected_feedback_reason_counts(
    settings: Settings | None = None,
) -> Counter[FeedbackCategory]:
    """Read only authoritative reasons tapped on rejected review decisions."""

    resolved = settings or get_settings()
    requested = _absolute_path(resolved.reviewer_feedback_path)
    protected = dedicated_storage_path(requested, "feedback")
    if not os.path.lexists(requested) and not os.path.lexists(protected):
        return Counter()
    return FeedbackStore.from_settings(resolved).rejected_reason_counts()


def load_feedback_account_scores(
    settings: Settings | None = None,
) -> dict[str, int]:
    """Return capped account-level approval signals without raw feedback."""

    resolved = settings or get_settings()
    requested = _absolute_path(resolved.reviewer_feedback_path)
    protected = dedicated_storage_path(requested, "feedback")
    if not os.path.lexists(requested) and not os.path.lexists(protected):
        return {}
    return FeedbackStore.from_settings(resolved).account_scores()


def feedback_source_priority(
    video: SourceVideoAsset,
    counts: Mapping[FeedbackCategory, int],
) -> tuple[float, ...]:
    """Return learned source-ranking dimensions ahead of the baseline score."""

    assessment = (
        video.media_analysis.visual_assessment
        if video.media_analysis is not None
        else None
    )
    priority: list[float] = []
    action_complaints = sum(
        counts.get(category, 0)
        for category in (
            FeedbackCategory.BORING_SOURCE,
            FeedbackCategory.NO_TENNIS_ACTION,
            FeedbackCategory.WEAK_MOMENT,
        )
    )
    if action_complaints:
        priority.extend(
            (
                float(assessment.active_point_visible) if assessment else 0.0,
                float(assessment.action_score) if assessment else float(source_content_score(video)),
                float(assessment.viral_moment_score) if assessment else 0.0,
            )
        )

    framing_complaints = sum(
        counts.get(category, 0)
        for category in (FeedbackCategory.BAD_CROP, FeedbackCategory.SQUISHED_VIDEO)
    )
    if framing_complaints:
        if assessment is not None:
            vertical_fit = float(assessment.vertical_fit_score)
        elif video.source_width and video.source_height:
            vertical_fit = 10.0 if video.source_height >= video.source_width else 7.0
        else:
            vertical_fit = 0.0
        priority.append(vertical_fit)

    if counts.get(FeedbackCategory.POOR_AUDIO, 0):
        has_audio = bool(video.media_analysis and video.media_analysis.has_audio)
        priority.append(float(has_audio))

    if counts.get(FeedbackCategory.SOURCE_WATERMARK, 0):
        watermark_free = bool(
            assessment is not None and not assessment.foreign_watermark_visible
        )
        priority.append(float(watermark_free))

    if counts.get(FeedbackCategory.AEP_STYLE_MISMATCH, 0):
        priority.extend(
            (
                float(assessment.shot_exchange_visible) if assessment else 0.0,
                float(assessment.point_payoff_visible) if assessment else 0.0,
                float(assessment.viral_moment_score) if assessment else 0.0,
            )
        )
    return tuple(priority)


def feedback_prefers_clean_footage(settings: Settings | None = None) -> bool:
    """Return whether prior feedback requires suppressing burned-in overlays."""

    counts = load_feedback_category_counts(settings)
    return any(
        counts.get(category, 0) > 0
        for category in (
            FeedbackCategory.TEXT_OBSTRUCTS_ACTION,
            FeedbackCategory.TEXT_STYLE,
            FeedbackCategory.TEXT_TOO_LONG,
        )
    )


def feedback_requires_watermark_scan(settings: Settings | None = None) -> bool:
    """Return whether every shortlisted source needs focused creator-mark review."""

    counts = load_feedback_category_counts(settings)
    return counts.get(FeedbackCategory.SOURCE_WATERMARK, 0) > 0


#: Backends that repair a watermarked source in place, as opposed to giving up on
#: it and looking for a clean one.
#:
#: Membership is load-bearing in a way that is easy to miss: an omission here does
#: not degrade the new backend, it switches the *whole* watermark-cleanup path off,
#: because `_should_clean_source_watermark` refuses to scan when substitution is
#: required. That is exactly what happened when `clean_plate_local` was added and
#: this set was not - the feature was configured, deployed, verified end to end,
#: and silently inert on the next real clip. Anything that is not "disabled"
#: belongs here.
REPAIRING_INPAINTING_BACKENDS = frozenset(
    {"propainter_local", "propainter_remote", "vsr_local", "clean_plate_local"}
)


def feedback_requires_clean_source_substitution(
    settings: Settings | None = None,
) -> bool:
    """Return whether watermarked sources must be replaced instead of repaired."""

    resolved = settings or get_settings()
    if (
        resolved.source_rights_confirmed
        and resolved.video_inpainting_backend in REPAIRING_INPAINTING_BACKENDS
        and watermark_repair_backend_allowed(resolved)
    ):
        return False
    return feedback_requires_watermark_scan(resolved)


def load_feedback_watermarked_source_keys(
    settings: Settings | None = None,
) -> frozenset[tuple[str, str]]:
    """Return exact platform/source IDs confirmed as branded by the reviewer."""

    resolved = settings or get_settings()
    requested = _absolute_path(resolved.reviewer_feedback_path)
    protected = dedicated_storage_path(requested, "feedback")
    if not os.path.lexists(requested) and not os.path.lexists(protected):
        return frozenset()
    return FeedbackStore.from_settings(resolved).source_keys_with_category(
        FeedbackCategory.SOURCE_WATERMARK
    )


def load_feedback_watermarked_accounts(
    settings: Settings | None = None,
) -> frozenset[str]:
    """Return accounts with repeated source-specific watermark confirmations."""

    resolved = settings or get_settings()
    requested = _absolute_path(resolved.reviewer_feedback_path)
    protected = dedicated_storage_path(requested, "feedback")
    if not os.path.lexists(requested) and not os.path.lexists(protected):
        return frozenset()
    return FeedbackStore.from_settings(resolved).accounts_with_category(
        FeedbackCategory.SOURCE_WATERMARK,
        min_distinct_sources=2,
    )


def load_feedback_watermark_intervals(
    source: SourceVideoAsset,
    settings: Settings | None = None,
) -> tuple[tuple[float, float], ...]:
    """Return exact rendered intervals previously reported for one source."""

    if source.source_id is None:
        return ()
    resolved = settings or get_settings()
    requested = _absolute_path(resolved.reviewer_feedback_path)
    protected = dedicated_storage_path(requested, "feedback")
    if not os.path.lexists(requested) and not os.path.lexists(protected):
        return ()
    return FeedbackStore.from_settings(resolved).watermark_intervals(
        platform=source.platform,
        source_id=source.source_id,
    )


def feedback_requests_editorial_edit(settings: Settings | None = None) -> bool:
    """Return whether prior reviews require a purposeful replay-based edit."""

    counts = load_feedback_category_counts(settings)
    return counts.get(FeedbackCategory.NEEDS_MEANINGFUL_EDIT, 0) > 0


@dataclass(frozen=True, slots=True)
class ReviewOutcomeCounts:
    """Aggregate review decisions over a window; counts only."""

    approved: int
    rejected: int
    reasons: Counter[FeedbackCategory]
    rejected_by_account: Counter[str]


class FeedbackStore:
    """Concurrency-safe private SQLite store for bounded reviewer feedback."""

    def __init__(
        self,
        path: Path,
        *,
        max_examples: int = 1_000,
        retention_days: int = 365,
    ) -> None:
        if max_examples < 1:
            raise ValueError("max_examples must be at least one")
        if retention_days < 1:
            raise ValueError("retention_days must be at least one")
        self.requested_path = _absolute_path(path)
        self.path = dedicated_storage_path(self.requested_path, "feedback")
        self.max_examples = max_examples
        self.retention_days = retention_days
        self._prepare_database()
        self.refresh_classifications()
        self.prune()

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> "FeedbackStore":
        resolved = settings or get_settings()
        return cls(
            resolved.reviewer_feedback_path,
            max_examples=resolved.reviewer_feedback_max_examples,
            retention_days=resolved.reviewer_feedback_retention_days,
        )

    def record(self, review: ReviewerFeedback) -> int:
        """Upsert one render review and return its local record id."""

        normalized = ReviewerFeedback.model_validate(review)
        created_at = normalized.created_at.astimezone(timezone.utc)
        cutoff = datetime.now(timezone.utc) - timedelta(days=self.retention_days)
        if created_at < cutoff:
            raise ValueError("review falls outside the configured retention window")
        # Classification is the fallback for a caller that passes raw text and
        # nothing else, not an override. The approval worker has already put the
        # reviewer's picked reason at the front of `categories`, and re-reading
        # the note here used to discard it - so a Reject with a reason *and* a
        # note about something else stored only what the prose happened to match.
        classified = (
            classify_feedback(normalized.feedback_text)
            if normalized.feedback_text
            else []
        )
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                # A follow-up note carries no reason of its own - the feedback
                # worker upserts the same (thread_id, render_id) with
                # reason=None for every late reply - so a missing reason means
                # "keep the one already on the row", never "erase it".
                reason = normalized.reason
                if reason is None:
                    existing = connection.execute(
                        "SELECT reason FROM reviewer_feedback"
                        " WHERE thread_id = ? AND render_id = ?",
                        (normalized.thread_id, normalized.render_id),
                    ).fetchone()
                    if existing is not None:
                        reason = _parse_stored_reason(existing["reason"])
                categories = _merge_categories(
                    reason=reason,
                    explicit=normalized.categories,
                    classified=classified,
                )
                categories_json = json.dumps(
                    [category.value for category in categories],
                    separators=(",", ":"),
                )
                connection.execute(
                    """
                    INSERT INTO reviewer_feedback (
                        thread_id, render_id, content_sha256, approved,
                        feedback_text, categories_json, reason, source_platform,
                        destination_platform, origin_account, source_id, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(thread_id, render_id) DO UPDATE SET
                        content_sha256 = excluded.content_sha256,
                        approved = excluded.approved,
                        feedback_text = excluded.feedback_text,
                        categories_json = excluded.categories_json,
                        reason = excluded.reason,
                        source_platform = excluded.source_platform,
                        destination_platform = excluded.destination_platform,
                        origin_account = excluded.origin_account,
                        source_id = excluded.source_id,
                        created_at = excluded.created_at
                    """,
                    (
                        normalized.thread_id,
                        normalized.render_id,
                        normalized.content_sha256,
                        int(normalized.approved),
                        normalized.feedback_text,
                        categories_json,
                        reason.value if reason else None,
                        normalized.source_platform.value,
                        normalized.destination_platform.value,
                        normalized.origin_account,
                        normalized.source_id,
                        created_at.isoformat(),
                    ),
                )
                row = connection.execute(
                    "SELECT id FROM reviewer_feedback WHERE thread_id = ? AND render_id = ?",
                    (normalized.thread_id, normalized.render_id),
                ).fetchone()
                self._prune_in_transaction(connection)
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        if row is None:  # pragma: no cover - insert and select share one transaction
            raise RuntimeError("review could not be read after persistence")
        return int(row["id"])

    def refresh_classifications(self) -> int:
        """Reclassify stored prose after deterministic category rules improve."""

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                rows = connection.execute(
                    """
                    SELECT id, feedback_text, categories_json, reason
                    FROM reviewer_feedback
                    WHERE feedback_text IS NOT NULL
                    """
                ).fetchall()
                changed = 0
                for row in rows:
                    # The prose is re-read, which is the point of this pass; the
                    # reason is re-sourced from its column rather than re-derived,
                    # because no classifier can recover a button press from text.
                    categories = _merge_categories(
                        reason=_parse_stored_reason(row["reason"]),
                        explicit=[],
                        classified=classify_feedback(str(row["feedback_text"])),
                    )
                    encoded = json.dumps(
                        [category.value for category in categories],
                        separators=(",", ":"),
                    )
                    if encoded == str(row["categories_json"]):
                        continue
                    connection.execute(
                        "UPDATE reviewer_feedback SET categories_json = ? WHERE id = ?",
                        (encoded, int(row["id"])),
                    )
                    changed += 1
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return changed

    def category_counts(self, *, limit: int | None = None) -> Counter[FeedbackCategory]:
        """Aggregate recent structured categories without returning raw prose."""

        resolved_limit = self.max_examples if limit is None else limit
        if not 1 <= resolved_limit <= self.max_examples:
            raise ValueError(f"limit must be between 1 and {self.max_examples}")
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT categories_json FROM reviewer_feedback
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (resolved_limit,),
            ).fetchall()
        counts: Counter[FeedbackCategory] = Counter()
        for row in rows:
            payload = json.loads(str(row["categories_json"]))
            if not isinstance(payload, list):
                raise ValueError("stored feedback categories must be a list")
            for value in payload:
                counts[FeedbackCategory(str(value))] += 1
        return counts

    def rejected_reason_counts(
        self,
        *,
        limit: int | None = None,
    ) -> Counter[FeedbackCategory]:
        """Aggregate authoritative tapped reasons from rejected decisions."""

        resolved_limit = self.max_examples if limit is None else limit
        if not 1 <= resolved_limit <= self.max_examples:
            raise ValueError(f"limit must be between 1 and {self.max_examples}")
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT reason FROM reviewer_feedback
                WHERE approved = 0 AND reason IS NOT NULL
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (resolved_limit,),
            ).fetchall()
        counts: Counter[FeedbackCategory] = Counter()
        for row in rows:
            reason = _parse_stored_reason(row["reason"])
            if reason is not None:
                counts[reason] += 1
        return counts

    def outcomes_since(self, since: datetime) -> "ReviewOutcomeCounts":
        """Fixed-category review totals since a moment, with no free text.

        Built for aggregate readers such as the performance review: it exposes
        counts keyed by the authoritative tapped reason and the origin account,
        and never a note, so nothing a reviewer typed can leave this store.
        """

        cutoff = since.astimezone(timezone.utc).isoformat()
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT approved, reason, origin_account FROM reviewer_feedback
                WHERE created_at >= ?
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (cutoff, self.max_examples),
            ).fetchall()
        approved = 0
        rejected = 0
        reasons: Counter[FeedbackCategory] = Counter()
        rejected_by_account: Counter[str] = Counter()
        for row in rows:
            if bool(row["approved"]):
                approved += 1
                continue
            rejected += 1
            reason = _parse_stored_reason(row["reason"])
            if reason is not None:
                reasons[reason] += 1
            if row["origin_account"]:
                rejected_by_account[
                    str(row["origin_account"]).casefold().lstrip("@")
                ] += 1
        return ReviewOutcomeCounts(
            approved=approved,
            rejected=rejected,
            reasons=reasons,
            rejected_by_account=rejected_by_account,
        )

    def creative_preference_profile(
        self,
        *,
        destination_platform: Platform | None = None,
    ) -> CreativePreferenceProfile:
        """Derive fixed typography and pacing rules from recent decisions."""

        where_clause = (
            "WHERE destination_platform = ?"
            if destination_platform is not None
            else ""
        )
        parameters: tuple[object, ...] = (
            (destination_platform.value, self.max_examples)
            if destination_platform is not None
            else (self.max_examples,)
        )
        with self._connection() as connection:
            rows = connection.execute(
                f"""
                SELECT approved, reason
                FROM reviewer_feedback
                {where_clause}
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                parameters,
            ).fetchall()
        approved_count = sum(bool(row["approved"]) for row in rows)
        rejected_rows = [row for row in rows if not bool(row["approved"])]
        rejected_counts: Counter[FeedbackCategory] = Counter()
        for row in rejected_rows:
            reason = _parse_stored_reason(row["reason"])
            if reason is not None:
                rejected_counts[reason] += 1

        text_complaints = sum(
            rejected_counts.get(category, 0)
            for category in (
                FeedbackCategory.TEXT_OBSTRUCTS_ACTION,
                FeedbackCategory.TEXT_STYLE,
                FeedbackCategory.TEXT_TOO_LONG,
            )
        )
        too_long = rejected_counts.get(FeedbackCategory.TOO_LONG, 0)
        too_short = rejected_counts.get(FeedbackCategory.TOO_SHORT, 0)
        target_duration = 36.0
        if too_long > too_short:
            target_duration = 30.0
        elif too_short > too_long:
            target_duration = 42.0

        replay_preferred = any(
            rejected_counts.get(category, 0) > 0
            for category in (
                FeedbackCategory.NEEDS_MEANINGFUL_EDIT,
                FeedbackCategory.AEP_STYLE_MISMATCH,
            )
        )
        typography_mode: Literal["minimal_action_safe", "letterbox_only"] = (
            "letterbox_only" if text_complaints else "minimal_action_safe"
        )
        max_overlay_seconds = 1.0 if text_complaints else 1.25
        instructions = [
            (
                "Use no text over the playable court; place one grounded context "
                f"line in available letterbox space for at most "
                f"{max_overlay_seconds:.2f} seconds."
                if typography_mode == "letterbox_only"
                else "Keep typography sparse, action-safe, and visible for no more "
                f"than {max_overlay_seconds:.2f} seconds."
            ),
            (
                "Aim near "
                f"{target_duration:.0f} seconds while preserving the complete point, "
                "setup, and payoff."
            ),
        ]
        if replay_preferred:
            instructions.append(
                "Use at most one short payoff replay when it adds meaning; never "
                "interrupt the live point."
            )
        if rejected_counts.get(FeedbackCategory.WEAK_HOOK, 0):
            instructions.append(
                "The opening second must identify a visible player or action and "
                "create curiosity without revealing an unsupported outcome."
            )

        reviewed_count = len(rows)
        return CreativePreferenceProfile(
            reviewed_count=reviewed_count,
            approved_count=approved_count,
            rejected_count=len(rejected_rows),
            approval_rate=(
                round(approved_count / reviewed_count, 4)
                if reviewed_count
                else None
            ),
            target_duration_seconds=target_duration,
            typography_mode=typography_mode,
            max_overlay_seconds=max_overlay_seconds,
            payoff_replay_preferred=replay_preferred,
            instructions=instructions,
        )

    def account_scores(self) -> dict[str, int]:
        """Score accepted sources positively and source-specific rejects negatively."""

        source_problem_categories = {
            FeedbackCategory.BORING_SOURCE,
            FeedbackCategory.NO_TENNIS_ACTION,
            FeedbackCategory.WEAK_MOMENT,
            FeedbackCategory.POOR_AUDIO,
            FeedbackCategory.SOURCE_WATERMARK,
        }
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT approved, origin_account, categories_json
                FROM reviewer_feedback
                WHERE origin_account IS NOT NULL
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (self.max_examples,),
            ).fetchall()
        scores: Counter[str] = Counter()
        for row in rows:
            account = str(row["origin_account"]).casefold().lstrip("@")
            categories = {
                FeedbackCategory(str(value))
                for value in json.loads(str(row["categories_json"]))
            }
            if categories & source_problem_categories:
                scores[account] -= 1
            elif bool(row["approved"]):
                scores[account] += 1
        return {
            account: max(-5, min(5, score))
            for account, score in scores.items()
            if score
        }

    def source_keys_with_category(
        self,
        category: FeedbackCategory,
    ) -> frozenset[tuple[str, str]]:
        """Return exact reviewed source keys carrying a quality category."""

        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT source_platform, source_id, categories_json
                FROM reviewer_feedback
                WHERE source_id IS NOT NULL
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (self.max_examples,),
            ).fetchall()
        matches: set[tuple[str, str]] = set()
        for row in rows:
            categories = {
                FeedbackCategory(str(value))
                for value in json.loads(str(row["categories_json"]))
            }
            if category in categories:
                matches.add((str(row["source_platform"]), str(row["source_id"])))
        return frozenset(matches)

    def accounts_with_category(
        self,
        category: FeedbackCategory,
        *,
        min_distinct_sources: int,
    ) -> frozenset[str]:
        """Return accounts repeatedly confirmed to carry a source defect."""

        if min_distinct_sources < 1:
            raise ValueError("min_distinct_sources must be positive")
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT origin_account, source_id, categories_json
                FROM reviewer_feedback
                WHERE origin_account IS NOT NULL AND source_id IS NOT NULL
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (self.max_examples,),
            ).fetchall()
        matched_sources: dict[str, set[str]] = {}
        for row in rows:
            categories = {
                FeedbackCategory(str(value))
                for value in json.loads(str(row["categories_json"]))
            }
            if category not in categories:
                continue
            account = str(row["origin_account"]).casefold().lstrip("@")
            matched_sources.setdefault(account, set()).add(str(row["source_id"]))
        return frozenset(
            account
            for account, source_ids in matched_sources.items()
            if len(source_ids) >= min_distinct_sources
        )

    def watermark_intervals(
        self,
        *,
        platform: Platform,
        source_id: str,
    ) -> tuple[tuple[float, float], ...]:
        """Return reported watermark intervals for one exact source asset."""

        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT feedback_text, categories_json
                FROM reviewer_feedback
                WHERE source_platform = ? AND source_id = ?
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (platform.value, source_id, self.max_examples),
            ).fetchall()
        intervals: list[tuple[float, float]] = []
        for row in rows:
            categories = {
                FeedbackCategory(str(value))
                for value in json.loads(str(row["categories_json"]))
            }
            if FeedbackCategory.SOURCE_WATERMARK not in categories:
                continue
            feedback_text = row["feedback_text"]
            if feedback_text is None:
                continue
            for interval in extract_feedback_watermark_intervals(
                str(feedback_text)
            ):
                if interval not in intervals:
                    intervals.append(interval)
        return tuple(intervals[:4])

    def prune(self) -> int:
        """Remove expired and over-limit records in one transaction."""

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                before = connection.total_changes
                self._prune_in_transaction(connection)
                removed = connection.total_changes - before
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return removed

    def _prune_in_transaction(self, connection: sqlite3.Connection) -> None:
        cutoff = datetime.now(timezone.utc) - timedelta(days=self.retention_days)
        connection.execute(
            "DELETE FROM reviewer_feedback WHERE created_at < ?",
            (cutoff.isoformat(),),
        )
        connection.execute(
            """
            DELETE FROM reviewer_feedback
            WHERE id NOT IN (
                SELECT id FROM reviewer_feedback
                ORDER BY created_at DESC, id DESC
                LIMIT ?
            )
            """,
            (self.max_examples,),
        )

    def _prepare_database(self) -> None:
        ensure_dedicated_storage_directory(self.requested_path.parent, "feedback")
        migrate_legacy_sqlite(
            self.requested_path,
            self.path,
            category="feedback",
        )
        secure_private_file(self.path, category="feedback")
        with self._connection() as connection:
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if version not in (0, SCHEMA_VERSION, 2):
                raise RuntimeError(f"unsupported reviewer feedback schema: {version}")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS reviewer_feedback (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    thread_id TEXT NOT NULL,
                    render_id TEXT NOT NULL,
                    content_sha256 TEXT NOT NULL,
                    approved INTEGER NOT NULL CHECK (approved IN (0, 1)),
                    feedback_text TEXT,
                    categories_json TEXT NOT NULL,
                    reason TEXT,
                    source_platform TEXT NOT NULL,
                    destination_platform TEXT NOT NULL,
                    origin_account TEXT,
                    source_id TEXT,
                    created_at TEXT NOT NULL,
                    UNIQUE (thread_id, render_id)
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS reviewer_feedback_created_idx
                ON reviewer_feedback (created_at DESC)
                """
            )
            # Additive, so a v1 file opens and keeps every row: the reason is
            # simply unknown for reviews recorded before it had anywhere to live.
            columns = {
                str(row["name"])
                for row in connection.execute(
                    "PRAGMA table_info(reviewer_feedback)"
                ).fetchall()
            }
            if "reason" not in columns:
                try:
                    connection.execute(
                        "ALTER TABLE reviewer_feedback ADD COLUMN reason TEXT"
                    )
                except sqlite3.OperationalError as exc:
                    # Two openers can pass the column check together on a
                    # fresh v1 file; the loser's ALTER must not fail the open.
                    if "duplicate column name" not in str(exc).casefold():
                        raise
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        self._tighten_permissions()
        connection = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA busy_timeout = 30000")
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = FULL")
            self._tighten_permissions()
            yield connection
        finally:
            connection.close()
            self._tighten_permissions()

    def _tighten_permissions(self) -> None:
        secure_private_file(self.path, category="feedback")
        for suffix in ("-wal", "-shm"):
            secure_private_file(Path(f"{self.path}{suffix}"), category="feedback")


def _sanitize_url_match(match: re.Match[str]) -> str:
    candidate = match.group(0)
    trailing = ""
    while candidate and candidate[-1] in ".,;:!?)]}":
        trailing = candidate[-1] + trailing
        candidate = candidate[:-1]
    try:
        parts = urlsplit(candidate)
        host = parts.hostname
        port_value = parts.port
    except ValueError:
        return "[redacted-url]" + trailing
    if not host:
        return "[redacted-url]" + trailing
    port = f":{port_value}" if port_value is not None else ""
    clean = urlunsplit((parts.scheme, f"{host}{port}", parts.path, "", ""))
    return clean + trailing


def _absolute_path(path: Path) -> Path:
    return Path(os.path.abspath(os.fspath(path.expanduser())))
