"""Pydantic data contracts for the Alcaraz Attack pipeline.

This module defines only structural handoff schemas and graph state. It does
not contain API clients, orchestration nodes, or business workflow execution.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime
from enum import Enum
from typing import Literal

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    ValidationInfo,
    computed_field,
    field_validator,
    model_validator,
)


MIN_ACCEPTABLE_SOURCE_SECONDS = 15.0
# YouTube accepts vertical Shorts well below 30 seconds. Production still
# prefers 30-45 seconds, but a rights-cleared complete point should not be lost
# solely because the source ends at 20-29 seconds. The source gate keeps this
# lower floor behind SOURCE_SHORT_EDIT_RESCUE_ENABLED.
MIN_TARGET_RENDER_SECONDS = 20.0
PREFERRED_TARGET_RENDER_SECONDS = 30.0
MAX_TARGET_RENDER_SECONDS = 45.0
# Lives here rather than in services.reviewer_feedback because that module
# imports this one, and PipelineState needs the same bound. Re-exported there
# so existing importers are undisturbed.
MAX_FEEDBACK_TEXT_LENGTH = 2_000
#: Categories one review may carry. The reviewer's picked reason takes the
#: first slot, so this also bounds what a classified note can crowd out.
MAX_FEEDBACK_CATEGORIES = 8
# Frame-rounding across up to 12 clips at 30 fps drifts at most ~0.4s, plus MP4
# container/audio padding (~0.2s). The rendered-duration gate widens the exact
# 20-45s clip-seconds bounds by this tolerance so a valid brief is never
# rejected after a full render.
RENDER_DURATION_TOLERANCE_SECONDS = 0.6
SOURCE_END_TOLERANCE_SECONDS = 0.1


def widened_render_window(
    approved_start: float,
    approved_end: float,
    *,
    source_duration: float | None,
    minimum_seconds: float = MIN_TARGET_RENDER_SECONDS,
) -> tuple[float, float] | None:
    """Return a window of at least the render floor, or None if the source cannot.

    A local analysis may approve an action window shorter than the caller's
    minimum: windows of 27.05s and 24.61s were both observed on 2026-08-17, and
    each one once reached CreativeBrief and raised there, failing the cycle and
    paging the operator every few minutes. A source that has the footage to
    spare should be widened; one that does not is a candidate to refuse unless
    the short-edit rescue explicitly chose the lower supported floor.

    Footage is borrowed from *before* the approved window first. Extending the
    end pulls in whatever the creator put after the action, which on these
    sources is the outro card - the same footage the payoff replay was removed
    for showing twice.

    The caller owns the MAX_TARGET_RENDER_SECONDS ceiling; widening never
    reaches it, because it stops at the floor.
    """

    limit = (
        source_duration
        if source_duration is not None and source_duration > 0
        else approved_end
    )
    start = max(0.0, approved_start)
    end = min(approved_end, limit)
    if not MIN_TARGET_RENDER_SECONDS <= minimum_seconds <= MAX_TARGET_RENDER_SECONDS:
        raise ValueError("minimum render window is outside the supported range")
    shortfall = minimum_seconds - (end - start)
    if shortfall <= 0:
        return round(start, 3), round(end, 3)

    borrowed_before = min(shortfall, start)
    start -= borrowed_before
    shortfall -= borrowed_before
    if shortfall > 0:
        borrowed_after = min(shortfall, max(0.0, limit - end))
        end += borrowed_after
        shortfall -= borrowed_after
    if shortfall > SOURCE_END_TOLERANCE_SECONDS:
        return None
    # What remains is sub-frame rounding the container absorbs: the same
    # long-standing tolerance that lets a 29.91s source render as 30s.
    return round(start, 3), round(end + shortfall, 3)


MIN_PACING_SECONDS = 1.5
MAX_PACING_SECONDS = 2.0
VERTICAL_ASPECT_RATIO = "9:16"
VERTICAL_WIDTH = 1080
VERTICAL_HEIGHT = 1920
# Untrusted source titles and descriptions reach the optimizer prompt, so a
# link, bare domain, @handle, or address planted there could otherwise be
# republished verbatim in the operator's own title or caption.
PROMOTIONAL_CONTACT_PATTERN = re.compile(
    r"https?://\S+"
    r"|www\.\S+"
    r"|[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+\.[A-Za-z]{2,}"
    r"|@[A-Za-z0-9._]{2,}"
    r"|\b[A-Za-z0-9-]+\.(?:com|net|org|io|ly|gg|tv|co)\b(?:/\S*)?",
    re.IGNORECASE,
)


class StrictSchema(BaseModel):
    """Base model for strict inter-agent contracts."""

    model_config = ConfigDict(
        extra="forbid",
        populate_by_name=True,
        str_strip_whitespace=True,
        validate_assignment=True,
    )


class PipelineStage(str, Enum):
    """Canonical graph stages used to route LangGraph state."""

    DISCOVERY = "discovery"
    SCOUTED = "scouted"
    STRATEGY = "strategy"
    RENDERING = "rendering"
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVED = "approved"
    REJECTED = "rejected"
    REVISING = "revising"
    PUBLISHED = "published"
    FAILED = "failed"


class Platform(str, Enum):
    """Supported source and publishing platforms."""

    YOUTUBE_SHORTS = "youtube_shorts"
    TIKTOK = "tiktok"


class YouTubePlaylist(str, Enum):
    """Destination playlists the optimizer is allowed to file a video under.

    Only the two roster playlists are auto-assigned. "Most Viewed Tennis Edits"
    and "Top 10 Most Insane Tennis Shots" are curated by hand - membership there
    is a judgement about performance or ranking that nothing in the metadata
    can decide, so the pipeline leaves them alone.
    """

    NEXT_GEN = "next_gen"
    GOAT_MOMENTS = "goat_moments"


class PipelineRoute(str, Enum):
    """Supported cross-platform repurposing directions."""

    YOUTUBE_TO_TIKTOK = "youtube_to_tiktok"
    TIKTOK_TO_YOUTUBE = "tiktok_to_youtube"


class DiscoveryMode(str, Enum):
    """How the Scout obtains candidates from the selected source platform."""

    PROFILES = "profiles"
    SEARCH = "search"


class RenderProvider(str, Enum):
    """Supported video rendering providers."""

    VEED = "veed"
    SHOTSTACK = "shotstack"
    REMOTION = "remotion"


class VideoEditRole(str, Enum):
    """Editorial purpose of one source-relative timeline block."""

    PRIMARY = "primary"
    REPLAY = "replay"


class ApprovalDecision(str, Enum):
    """Human approval gate decisions."""

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class TikTokPrivacyLevel(str, Enum):
    """Privacy options returned by TikTok creator-info responses."""

    PUBLIC_TO_EVERYONE = "PUBLIC_TO_EVERYONE"
    MUTUAL_FOLLOW_FRIENDS = "MUTUAL_FOLLOW_FRIENDS"
    FOLLOWER_OF_CREATOR = "FOLLOWER_OF_CREATOR"
    SELF_ONLY = "SELF_ONLY"


class PublicationState(str, Enum):
    """Terminal state returned after a provider accepts and processes a post."""

    COMPLETED = "completed"
    DRAFTED = "drafted"
    """Accepted into the creator's TikTok inbox as a notification they must tap.

    Not a draft in the app's Drafts folder - that folder is local to the phone
    and no API writes to it. The state keeps its name for the ledger's sake.
    """


class FactVerificationStatus(str, Enum):
    """Verification status for a factual claim extracted from transcript text."""

    NOT_REQUIRED = "not_required"
    VERIFIED = "verified"
    UNVERIFIED = "unverified"
    REJECTED = "rejected"


class FactCheckItem(StrictSchema):
    """A transcript claim and its factual verification state."""

    claim: str = Field(
        ...,
        min_length=1,
        max_length=2_000,
        description="The statement extracted from the source video transcript.",
    )
    status: FactVerificationStatus = Field(
        ...,
        description="The verification outcome for the extracted claim.",
    )
    source_url: HttpUrl | None = Field(
        default=None,
        description="The URL proving or disproving the claim, when available.",
    )
    verified_at: datetime | None = Field(
        default=None,
        description="The timestamp when the claim was verified or rejected.",
    )

    @model_validator(mode="after")
    def verified_items_require_evidence(self) -> "FactCheckItem":
        """Require evidence metadata for claims marked as verified or rejected."""

        if self.status in {
            FactVerificationStatus.VERIFIED,
            FactVerificationStatus.REJECTED,
        }:
            if self.source_url is None:
                raise ValueError("verified or rejected fact checks require source_url")
            if self.verified_at is None:
                raise ValueError("verified or rejected fact checks require verified_at")
        return self


class SourceVisualAssessment(StrictSchema):
    """Local vision-model assessment of sampled source-video frames."""

    content_type: Literal[
        "live_match",
        "practice",
        "reaction",
        "behind_the_scenes",
        "interview",
        "talking_head",
        "slideshow",
        "graphics",
        "unknown",
    ] = Field(
        ...,
        description="Dominant visual content type found in the sampled frames.",
    )
    tennis_court_visible: bool = Field(
        ...,
        description="Whether a tennis court is clearly visible.",
    )
    active_point_visible: bool = Field(
        ...,
        description="Whether sampled frames show active competitive tennis play.",
    )
    multiple_players_visible: bool = Field(
        ...,
        description="Whether both sides of a point are represented in the footage.",
    )
    shot_exchange_visible: bool = Field(
        default=False,
        description=(
            "Whether ordered frames show at least one returned-shot exchange between "
            "opponents rather than only a serve, pose, or isolated stroke."
        ),
    )
    point_payoff_visible: bool = Field(
        default=False,
        description=(
            "Whether the sampled sequence visibly reaches an outcome, winner, error, "
            "or meaningful player or crowd reaction."
        ),
    )
    coherent_single_moment: bool = Field(
        default=False,
        description=(
            "Whether the ordered frames belong to one coherent tennis point or "
            "immediate payoff sequence rather than a montage of unrelated moments."
        ),
    )
    scoreboard_or_match_context_visible: bool = Field(
        ...,
        description="Whether the footage provides visible match or tournament context.",
    )
    large_obstructive_text: bool = Field(
        ...,
        description="Whether large text or graphics materially obstruct the tennis action.",
    )
    ranking_or_list_format: bool = Field(
        ...,
        description="Whether the source is already edited as a ranking, countdown, or list.",
    )
    persistent_decorative_text: bool = Field(
        ...,
        description="Whether decorative titles or labels remain visible across several frames.",
    )
    foreign_watermark_visible: bool = Field(
        ...,
        description="Whether another social platform or creator watermark is visible.",
    )
    video_quality_score: int = Field(
        ...,
        ge=0,
        le=10,
        description="Perceived sharpness and watchability score from zero to ten.",
    )
    action_score: int = Field(
        ...,
        ge=0,
        le=10,
        description="Visible tennis action intensity score from zero to ten.",
    )
    vertical_fit_score: int = Field(
        ...,
        ge=0,
        le=10,
        description=(
            "Ability to frame the action safely with contain scaling and optional "
            "letterboxing, without cropping, zooming, squeezing, or stretching."
        ),
    )
    viral_moment_score: int = Field(
        ...,
        ge=0,
        le=10,
        description="Estimated strength of the moment as a complete short-form story.",
    )
    summary: str = Field(
        ...,
        min_length=1,
        max_length=500,
        description="Brief grounded description of what is visible in the sampled frames.",
    )

# Footage content types an edited tennis format may carry. Graphics, slideshows,
# talking heads, practice and unknown content never qualify as one.
EDIT_FORMAT_CONTENT_TYPES = frozenset(
    {"live_match", "reaction", "interview", "behind_the_scenes"}
)


def admits_edit_format(assessment: SourceVisualAssessment, *, enabled: bool) -> bool:
    """Whether an assessment is a tribute, montage, interview or caption edit of
    real tennis footage that the operator chose to accept.

    Only the single-live-point requirements are waived for it: a visible court
    and real footage are required here, and every text, watermark, framing and
    story-strength gate still applies where it is checked.
    """

    return bool(
        enabled
        and assessment.tennis_court_visible
        and assessment.content_type in EDIT_FORMAT_CONTENT_TYPES
    )


class SourceMediaAnalysis(StrictSchema):
    """Deterministic local probe and optional vision analysis of one source."""

    duration_seconds: float = Field(
        ...,
        gt=0,
        description="Duration reported by ffprobe in seconds.",
    )
    width: int = Field(..., gt=0, description="Display width of the source video.")
    height: int = Field(..., gt=0, description="Display height of the source video.")
    fps: float = Field(..., gt=0, description="Average video frame rate.")
    bitrate_bps: int = Field(
        default=0,
        ge=0,
        description="Container or video-stream bitrate in bits per second.",
    )
    has_audio: bool = Field(
        ...,
        description="Whether the source contains an audio stream.",
    )
    mean_audio_db: float | None = Field(
        default=None,
        description="Mean audio level reported by FFmpeg, when measurable.",
    )
    mean_motion_score: float = Field(
        ...,
        ge=0,
        description="Mean frame-difference score inside the recommended render window.",
    )
    peak_motion_score: float = Field(
        ...,
        ge=0,
        description="Peak frame-difference score inside the recommended render window.",
    )
    scene_change_count: int = Field(
        default=0,
        ge=0,
        description="Approximate count of large visual transitions in sampled frames.",
    )
    black_frame_ratio: float = Field(
        default=0.0,
        ge=0,
        le=1,
        description="Share of the recommended render window detected as fully black.",
    )
    blur_score: float | None = Field(
        default=None,
        ge=0,
        description="Mean blur value reported by FFmpeg, when available.",
    )
    recommended_start_time: float = Field(
        ...,
        ge=0,
        description="Start of the strongest contiguous render window.",
    )
    recommended_end_time: float = Field(
        ...,
        gt=0,
        description="End of the strongest contiguous render window.",
    )
    technical_quality_score: float = Field(
        ...,
        ge=0,
        le=100,
        description="Deterministic technical quality score from zero to one hundred.",
    )
    visible_player_names: list[str] = Field(
        default_factory=list,
        max_length=8,
        description=(
            "Player names recovered from readable on-screen labels by local OCR; "
            "empty when names are not legible."
        ),
    )
    visible_event_text: str | None = Field(
        default=None,
        max_length=120,
        description=(
            "Event or location text recovered by local OCR without interpreting it "
            "as a score."
        ),
    )
    visual_assessment: SourceVisualAssessment | None = Field(
        default=None,
        description="Optional assessment produced by a local Ollama vision model.",
    )

    @field_validator("visible_player_names")
    @classmethod
    def validate_visible_player_names(cls, value: list[str]) -> list[str]:
        """Keep only bounded, distinct names copied from visible labels."""

        normalized: list[str] = []
        seen: set[str] = set()
        for item in value:
            name = " ".join(item.split())
            if not name or len(name) > 80:
                raise ValueError("visible player names must contain 1-80 characters")
            key = name.casefold()
            if key in {"unknown", "player", "player 1", "player 2"}:
                continue
            if key not in seen:
                seen.add(key)
                normalized.append(name)
        return normalized

    @computed_field(return_type=float)
    @property
    def quality_score(self) -> float:
        """Combine technical quality with semantic tennis-action quality."""

        return self.combined_quality_score()

    def combined_quality_score(self, *, admitted_edit_format: bool = False) -> float:
        """The combined score; an admitted edit format skips the live-point penalty.

        ``quality_score`` cannot read settings, so the gate passes
        ``admitted_edit_format`` itself when the operator accepts edited
        formats. Every other penalty applies unchanged.
        """

        if self.visual_assessment is None:
            return round(self.technical_quality_score, 2)

        assessment = self.visual_assessment
        semantic_score = (
            (assessment.video_quality_score * 2.0)
            + (assessment.action_score * 4.0)
            + assessment.vertical_fit_score
            + (assessment.viral_moment_score * 3.0)
        )
        if assessment.content_type in {"talking_head", "slideshow", "graphics"}:
            semantic_score -= 30
        if assessment.large_obstructive_text:
            semantic_score -= 10
        if assessment.ranking_or_list_format:
            semantic_score -= 30
        if assessment.persistent_decorative_text:
            semantic_score -= 20
        if not assessment.active_point_visible and not admitted_edit_format:
            semantic_score -= 20
        semantic_score = min(100.0, max(0.0, semantic_score))
        return round((self.technical_quality_score * 0.4) + (semantic_score * 0.6), 2)

    @model_validator(mode="after")
    def validate_recommended_window(self) -> "SourceMediaAnalysis":
        """Keep the recommended range inside the probed source duration."""

        if self.recommended_end_time <= self.recommended_start_time:
            raise ValueError("recommended_end_time must be greater than recommended_start_time")
        if (
            self.recommended_end_time
            > self.duration_seconds + SOURCE_END_TOLERANCE_SECONDS
        ):
            raise ValueError("recommended render window exceeds source duration")
        return self


class SourceVideoAsset(StrictSchema):
    """Scout handoff describing one un-watermarked source video asset."""

    platform: Platform = Field(
        ...,
        description="The platform where the source video was discovered.",
    )
    origin_account: str = Field(
        ...,
        min_length=1,
        max_length=200,
        description="The AEP username or account identifier that posted the source video.",
    )
    video_url: HttpUrl = Field(
        ...,
        description="Source page or direct media URL returned by the discovery provider.",
    )
    source_id: str | None = Field(
        default=None,
        max_length=300,
        description="Stable platform video identifier used for caching and deduplication.",
    )
    published_at: datetime | None = Field(
        default=None,
        description="Original platform publication timestamp when available.",
    )
    duration_seconds: float | None = Field(
        default=None,
        ge=0,
        description="Source video duration in seconds when the scraper reports it.",
    )
    view_count: int = Field(
        ...,
        ge=0,
        description="Total view count reported by the scraping provider.",
    )
    like_count: int = Field(
        default=0,
        ge=0,
        description="Total like count reported by the scraping provider.",
    )
    share_count: int = Field(
        default=0,
        ge=0,
        description="Total share count reported by the scraping provider.",
    )
    comment_count: int = Field(
        ...,
        ge=0,
        description="Total comment count reported by the scraping provider.",
    )
    save_count: int = Field(
        ...,
        ge=0,
        description="Total save count reported by the scraping provider.",
    )
    audio_id: str = Field(
        ...,
        min_length=1,
        max_length=500,
        description="Source platform audio or sound identifier.",
    )
    raw_transcript: str = Field(
        ...,
        min_length=1,
        max_length=10_000,
        description="Transcript text returned by the scraping provider.",
    )
    source_width: int | None = Field(
        default=None,
        gt=0,
        description="Source width reported by discovery before local probing.",
    )
    source_height: int | None = Field(
        default=None,
        gt=0,
        description="Source height reported by discovery before local probing.",
    )
    media_analysis: SourceMediaAnalysis | None = Field(
        default=None,
        description="Local technical and semantic quality assessment for this source.",
    )

    @computed_field(return_type=int)
    @property
    def engagement_score(self) -> int:
        """Views + comments * 5 + saves * 10."""

        return self.view_count + (self.comment_count * 5) + (self.save_count * 10)

    @computed_field(return_type=float)
    @property
    def weighted_engagement_rate(self) -> float:
        """Return a view-normalized interaction rate for cross-account ranking."""

        if self.view_count <= 0:
            return 0.0
        weighted_interactions = (
            self.like_count
            + (self.comment_count * 4)
            + (self.share_count * 6)
            + (self.save_count * 8)
        )
        return round(weighted_interactions / self.view_count, 6)


class VideoEditClip(StrictSchema):
    """One clip block in the planned short-form edit timeline."""

    start_time: float = Field(
        ...,
        ge=0,
        description="Clip start time in seconds within the source video.",
    )
    end_time: float = Field(
        ...,
        gt=0,
        description="Clip end time in seconds within the source video.",
    )
    overlay_text: str | None = Field(
        default=None,
        max_length=120,
        description="Optional burned-in text to display during this clip.",
    )
    role: VideoEditRole = Field(
        default=VideoEditRole.PRIMARY,
        description="Editorial purpose used by the renderer for restrained treatments.",
    )
    playback_rate: float = Field(
        default=1.0,
        ge=0.5,
        le=2.0,
        description=(
            "Source playback speed; values below one are reserved for purposeful "
            "payoff emphasis rather than changing source geometry."
        ),
    )

    @computed_field(return_type=float)
    @property
    def duration_seconds(self) -> float:
        """Rendered clip duration in seconds after playback-speed adjustment."""

        return round((self.end_time - self.start_time) / self.playback_rate, 3)

    @field_validator("end_time")
    @classmethod
    def end_time_must_follow_start_time(
        cls,
        value: float,
        info: ValidationInfo,
    ) -> float:
        """Ensure each edit block has a positive duration."""

        start_time = info.data.get("start_time")
        if start_time is not None and value <= start_time:
            raise ValueError("end_time must be greater than start_time")
        return value


class CreativeBrief(StrictSchema):
    """Strategist handoff consumed by the video editing agent."""

    source: SourceVideoAsset = Field(
        ...,
        description="The selected source asset this creative plan is based on.",
    )
    hook_text: str = Field(
        ...,
        min_length=1,
        max_length=100,
        description="The front-loaded hook text promised in the first three seconds.",
    )
    format_variant: Literal["highlight", "analysis"] = Field(
        default="highlight",
        description="Creative experiment treatment rendered for this exact source.",
    )
    experiment_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$",
        description="Stable experiment identifier, or None outside an experiment.",
    )
    analysis_text: str | None = Field(
        default=None,
        min_length=3,
        max_length=80,
        description=(
            "Grounded mid-video observation used only by the analysis edit variant."
        ),
    )
    clips: list[VideoEditClip] = Field(
        ...,
        min_length=1,
        description="Sequential clip blocks that make up the final edit.",
    )
    fact_checks: list[FactCheckItem] = Field(
        default_factory=list,
        max_length=20,
        description="Verification records for transcript-derived factual claims.",
    )

    @model_validator(mode="after")
    def analysis_variant_requires_grounded_text(self) -> "CreativeBrief":
        if self.format_variant == "analysis" and self.analysis_text is None:
            raise ValueError("analysis format requires analysis_text")
        if self.format_variant == "highlight" and self.analysis_text is not None:
            raise ValueError("highlight format cannot carry analysis_text")
        if self.analysis_text and PROMOTIONAL_CONTACT_PATTERN.search(self.analysis_text):
            raise ValueError("analysis text cannot contain links, handles, or addresses")
        return self

    @model_validator(mode="after")
    def validate_total_duration(self) -> "CreativeBrief":
        """Require a 20-45 second aggregate edit duration."""

        total_duration = sum(clip.duration_seconds for clip in self.clips)
        if total_duration < MIN_TARGET_RENDER_SECONDS:
            raise ValueError(
                f"combined clip duration must be at least {MIN_TARGET_RENDER_SECONDS} seconds"
            )
        if total_duration > MAX_TARGET_RENDER_SECONDS:
            raise ValueError(
                f"combined clip duration must not exceed {MAX_TARGET_RENDER_SECONDS} seconds"
            )
        return self

    @model_validator(mode="after")
    def validate_visual_pacing_frequency(self) -> "CreativeBrief":
        """Preserve complete points while preventing unusably short cuts or text spam."""

        if len(self.clips) > 12:
            raise ValueError("CreativeBrief cannot contain more than 12 source clips")

        for clip in self.clips:
            if clip.duration_seconds < 0.75:
                raise ValueError("each source clip must be at least 0.75 seconds long")
            if (
                self.source.duration_seconds is not None
                and clip.end_time
                > self.source.duration_seconds + SOURCE_END_TOLERANCE_SECONDS
            ):
                raise ValueError("clip end_time exceeds the known source duration")
            analysis = self.source.media_analysis
            if analysis is not None and (
                clip.start_time
                < analysis.recommended_start_time - SOURCE_END_TOLERANCE_SECONDS
                or clip.end_time
                > analysis.recommended_end_time + SOURCE_END_TOLERANCE_SECONDS
            ):
                raise ValueError("clip exceeds the approved media-analysis window")

        overlay_count = sum(clip.overlay_text is not None for clip in self.clips)
        if overlay_count > 4:
            raise ValueError("CreativeBrief cannot contain more than 4 text overlays")
        return self

    @field_validator("fact_checks")
    @classmethod
    def disallow_unresolved_fact_checks(
        cls,
        value: list[FactCheckItem],
    ) -> list[FactCheckItem]:
        """Prevent unverified or rejected factual claims from entering a brief."""

        invalid_statuses = {
            FactVerificationStatus.UNVERIFIED,
            FactVerificationStatus.REJECTED,
        }
        if any(item.status in invalid_statuses for item in value):
            raise ValueError("CreativeBrief cannot contain unverified or rejected fact checks")
        return value


class WatermarkRepairQA(StrictSchema):
    """Secret-free evidence from the independent repair-quality verifier."""

    backend: Literal["clean_plate_local"] = "clean_plate_local"
    profile: Literal["balanced", "strict"]
    verification_schema: Literal[1, 2] = 1
    regions_checked: int = Field(..., ge=1)
    frames_checked: int = Field(..., ge=1)
    frames_repaired: int = Field(..., ge=1)
    frames_without_donor: int = Field(..., ge=0)
    max_subject_pixels: int = Field(..., ge=0)
    subject_pixels_limit: int = Field(..., ge=0)
    worst_guessed_share: float = Field(..., ge=0.0, le=1.0)
    guessed_share_limit: float = Field(..., ge=0.0, le=1.0)
    min_donor_depth: int = Field(..., ge=0)
    donor_depth_minimum: int = Field(..., ge=1)
    checks_passed: list[
        Literal[
            "subject",
            "residual",
            "containment",
            "coverage",
            "timing",
            "seam",
            "flicker",
        ]
    ] = Field(..., min_length=4, max_length=7)
    max_seam_excess: float = Field(default=0.0, ge=0.0, le=255.0)
    seam_excess_limit: float = Field(default=0.0, ge=0.0, le=255.0)
    max_flicker_excess: float = Field(default=0.0, ge=0.0, le=255.0)
    flicker_excess_limit: float = Field(default=0.0, ge=0.0, le=255.0)
    shot_boundaries_respected: bool = True
    preview_sha256: list[str] = Field(default_factory=list, max_length=8)
    evidence_sha256: str = Field(..., pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def require_a_passing_quality_record(self) -> "WatermarkRepairQA":
        required = {"subject", "containment", "coverage", "timing"}
        if self.verification_schema >= 2:
            required.update({"seam", "flicker"})
            if self.profile == "strict":
                required.add("residual")
        if not required.issubset(self.checks_passed):
            raise ValueError("watermark repair QA requires every preservation check")
        if self.frames_without_donor:
            raise ValueError("watermark repair QA cannot contain missing donors")
        if self.max_subject_pixels > self.subject_pixels_limit:
            raise ValueError("watermark repair QA exceeds its subject-contact limit")
        if self.worst_guessed_share > self.guessed_share_limit:
            raise ValueError("watermark repair QA exceeds its invented-fill limit")
        if self.min_donor_depth < self.donor_depth_minimum:
            raise ValueError("watermark repair QA is below its donor-depth minimum")
        if self.max_seam_excess > self.seam_excess_limit:
            raise ValueError("watermark repair QA exceeds its seam limit")
        if self.max_flicker_excess > self.flicker_excess_limit:
            raise ValueError("watermark repair QA exceeds its flicker limit")
        if not self.shot_boundaries_respected:
            raise ValueError("watermark repair QA crossed a shot boundary")
        if any(not re.fullmatch(r"[a-f0-9]{64}", digest) for digest in self.preview_sha256):
            raise ValueError("watermark repair QA preview digests must be SHA-256")
        return self


class RenderedAsset(StrictSchema):
    """Editor handoff describing a render provider job and result."""

    provider: RenderProvider = Field(
        ...,
        description="The cloud rendering provider used for this output.",
    )
    render_id: str = Field(
        ...,
        min_length=1,
        max_length=300,
        description="Provider render job identifier.",
    )
    cdn_url: HttpUrl | None = Field(
        default=None,
        description="CDN URL for the rendered MP4, once rendering succeeds.",
    )
    output_path: str | None = Field(
        default=None,
        description="Absolute local filesystem path to the rendered MP4 for self-hosted renders.",
    )
    content_sha256: str | None = Field(
        default=None,
        pattern=r"^[a-f0-9]{64}$",
        description="SHA-256 digest binding human approval to the published bytes.",
    )
    duration_seconds: float | None = Field(
        default=None,
        gt=0,
        description="Probed duration of the rendered MP4.",
    )
    width: int | None = Field(
        default=None,
        gt=0,
        description="Probed rendered-video width.",
    )
    height: int | None = Field(
        default=None,
        gt=0,
        description="Probed rendered-video height.",
    )
    error_message: str | None = Field(
        default=None,
        max_length=1_000,
        description="Provider error details when rendering fails.",
    )
    failure_kind: Literal[
        "source_access",
        "source_processing",
        "watermark_removal",
        "render",
        "output_validation",
    ] | None = Field(
        default=None,
        description=(
            "Stable failure class used by orchestration to choose between retrying "
            "the same work and selecting another source."
        ),
    )
    failure_code: str | None = Field(
        default=None,
        min_length=2,
        max_length=64,
        pattern=r"^[a-z][a-z0-9_]+$",
        description="Stable machine-readable failure code used by retry policy.",
    )
    processing_notes: list[str] = Field(
        default_factory=list,
        max_length=20,
        description=(
            "Non-secret renderer decisions such as licensed inpainting application "
            "or deterministic fallback selection."
        ),
    )
    phase_timings: dict[str, float] = Field(
        default_factory=dict,
        max_length=12,
        description="Bounded wall-clock seconds for renderer phases.",
    )
    watermark_repair_qa: WatermarkRepairQA | None = Field(
        default=None,
        description=(
            "Independent preservation and donor-provenance evidence for a source "
            "watermark repair. The final output hash remains the binding for the "
            "exact bytes shown in Telegram."
        ),
    )
    watermark_qa_preview_paths: list[str] = Field(
        default_factory=list,
        max_length=8,
        description=(
            "Owner-only before/after/difference contact sheets sent beside the "
            "Telegram review. Their bytes are bound by watermark_repair_qa."
        ),
    )
    source_mark_repair_attempted: bool = Field(
        default=False,
        description=(
            "Whether a rights-gated inpainting backend actually ran. Used to keep "
            "repair-health telemetry separate from rights and canary refusals."
        ),
    )
    source_mark_resolution: (
        Literal["shifted", "trimmed", "repaired", "cropped"] | None
    ) = Field(
        default=None,
        description=(
            "How a detected source watermark was dealt with, or None when none was "
            "detected. None and 'repaired' are the two that must never be confused "
            "with the rest: None means nothing was looked at or nothing was found, "
            "and 'repaired' means pixels were synthesised. 'shifted', 'trimmed' and "
            "'cropped' all mean the edit moved away from the mark, so no pixel was "
            "invented and there is nothing for a reviewer to judge."
        ),
    )
    source_mark_unrepairable: bool = Field(
        default=False,
        description=(
            "The render failed because a detected source watermark could not be "
            "removed, rather than because the machine was busy. The distinction is "
            "what makes a retry worth attempting or not: render failures are "
            "overwhelmingly timeouts under contention and retrying those is sound, "
            "but this one re-runs the same detector over the same footage and "
            "reaches the same answer, at the cost of a second full attempt."
        ),
    )

    @field_validator("phase_timings")
    @classmethod
    def validate_phase_timings(cls, value: dict[str, float]) -> dict[str, float]:
        normalized: dict[str, float] = {}
        for name, seconds in value.items():
            if not re.fullmatch(r"[a-z][a-z0-9_]{0,47}", name):
                raise ValueError("render phase names must be stable identifiers")
            duration = float(seconds)
            if not math.isfinite(duration) or duration < 0:
                raise ValueError("render phase timings must be finite and non-negative")
            normalized[name] = round(duration, 3)
        return normalized


class OptimizedMetadata(StrictSchema):
    """Optimizer handoff containing platform-specific SEO metadata."""

    platform: Platform = Field(
        ...,
        description="Publishing platform this metadata is optimized for.",
    )
    title: str = Field(
        ...,
        min_length=1,
        max_length=100,
        description="SEO-optimized title or title-equivalent metadata.",
    )
    caption: str = Field(
        ...,
        min_length=1,
        max_length=2200,
        description="Platform-specific caption or description text.",
    )
    tags: list[str] = Field(
        default_factory=list,
        max_length=40,
        description=(
            "Platform keyword tags, without the # prefix where applicable. "
            "YouTube caps the FIELD at 500 characters rather than by count, and "
            "that field is the one place misspellings can be caught, so the "
            "budget is spent in characters not entries."
        ),
    )
    hashtags: list[str] = Field(
        default_factory=list,
        max_length=12,
        description=(
            "Platform-specific hashtag payload. TikTok wants roughly ten across "
            "niche, mid and broad tiers; YouTube wants five to seven plus #shorts."
        ),
    )
    attribution: str | None = Field(
        default=None,
        max_length=200,
        description=(
            "Source credit copied verbatim from the operator's rights grant when "
            "the permission requires attribution."
        ),
    )
    source_credit: str | None = Field(
        default=None,
        max_length=200,
        description=(
            "Deterministic courtesy credit derived from the selected source, "
            "separate from any rights-grant condition."
        ),
    )
    playlist: YouTubePlaylist | None = Field(
        default=None,
        description=(
            "YouTube playlist this video is filed under. None means no playlist "
            "matched and the video is left for manual curation. Always None for "
            "TikTok, which has no playlist equivalent."
        ),
    )

    @field_validator("title", "caption")
    @classmethod
    def text_must_not_carry_contacts(cls, value: str) -> str:
        """Reject links, handles, and addresses copied from untrusted source text."""

        if PROMOTIONAL_CONTACT_PATTERN.search(value):
            raise ValueError(
                "title and caption cannot contain links, handles, or addresses"
            )
        return value

    @field_validator("attribution")
    @classmethod
    def attribution_must_be_one_credit_line(cls, value: str | None) -> str | None:
        """Bound the credit line without applying the contact check to it.

        Attribution is authored by the operator in the rights ledger, not by the
        model and not copied from scraped source text, so a handle such as
        "via @account" is legitimate here and nowhere else in this schema.
        """

        if value is None:
            return None
        if not value.strip() or any(ord(character) < 32 for character in value):
            raise ValueError("attribution must be a nonblank single-line credit")
        return value

    @field_validator("source_credit")
    @classmethod
    def source_credit_must_be_one_line(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.strip() or any(ord(character) < 32 for character in value):
            raise ValueError("source_credit must be a nonblank single-line credit")
        return value

    @field_validator("tags")
    @classmethod
    def tags_must_be_bounded(cls, value: list[str]) -> list[str]:
        """Reject blank, control-bearing, or oversized keyword tags."""

        if any(
            not tag.strip()
            or len(tag) > 50
            or any(ord(character) < 32 for character in tag)
            for tag in value
        ):
            raise ValueError("tags must be printable, nonblank, and at most 50 characters")
        return value

    @field_validator("hashtags")
    @classmethod
    def hashtags_must_not_be_blank(cls, value: list[str]) -> list[str]:
        """Reject empty hashtag tokens."""

        if any(not hashtag.strip() for hashtag in value):
            raise ValueError("hashtags cannot contain blank entries")
        if any(len(hashtag) > 50 for hashtag in value):
            raise ValueError("hashtags cannot exceed 50 characters")
        return value

    @model_validator(mode="after")
    def playlist_belongs_to_youtube(self) -> "OptimizedMetadata":
        """Reject a playlist on a platform that has no playlists."""

        if self.playlist is not None and self.platform != Platform.YOUTUBE_SHORTS:
            raise ValueError("playlist is only meaningful for youtube_shorts metadata")
        return self


class TrendMetadataProfile(StrictSchema):
    """Bounded public-metadata patterns supplied to the platform optimizer."""

    platform: Platform = Field(
        ...,
        description="Platform whose public metadata was sampled for trend signals.",
    )
    sample_size: int = Field(
        ...,
        ge=0,
        le=100,
        description="Number of unique public video records used for the profile.",
    )
    observed_titles: list[str] = Field(
        default_factory=list,
        max_length=5,
        description=(
            "Short, sanitized examples of high-engagement title or caption openings."
        ),
    )
    observed_captions: list[str] = Field(
        default_factory=list,
        max_length=5,
        description="Short, sanitized examples of high-engagement descriptions.",
    )
    recurring_hashtags: list[str] = Field(
        default_factory=list,
        max_length=12,
        description="Frequently observed hashtags ranked by trend score.",
    )
    recurring_phrases: list[str] = Field(
        default_factory=list,
        max_length=12,
        description="Frequently observed short-form tennis phrases.",
    )
    recurring_tags: list[str] = Field(
        default_factory=list,
        max_length=12,
        description="Frequently observed keyword tags without a hashtag prefix.",
    )
    external_search_used: bool = Field(
        default=False,
        description="Whether a bounded external niche search supplemented the seed pool.",
    )
    generated_at: datetime = Field(
        ...,
        description="UTC timestamp when this profile was generated.",
    )

    @field_validator(
        "observed_titles",
        "observed_captions",
        "recurring_hashtags",
        "recurring_phrases",
        "recurring_tags",
    )
    @classmethod
    def trend_text_must_be_bounded(cls, value: list[str]) -> list[str]:
        """Reject blank or control-bearing trend text before it reaches an LLM prompt."""

        if any(
            not item.strip() or any(ord(character) < 32 for character in item)
            for item in value
        ):
            raise ValueError("trend metadata text must be printable and nonblank")
        if any(len(item) > 240 for item in value):
            raise ValueError("trend metadata examples cannot exceed 240 characters")
        return value

    @field_validator("recurring_hashtags")
    @classmethod
    def recurring_hashtags_must_be_normalized(cls, value: list[str]) -> list[str]:
        """Require normalized hashtag tokens in the optimizer handoff."""

        if any(
            not item.startswith("#")
            or len(item) < 2
            or any(not (character.isalnum() or character in {"_", "#"}) for character in item)
            for item in value
        ):
            raise ValueError("recurring hashtags must be normalized #tag tokens")
        return value


class TikTokCreatorOptions(StrictSchema):
    """Latest TikTok account permissions displayed during human approval."""

    creator_username: str = Field(..., min_length=1, max_length=100)
    creator_nickname: str = Field(..., min_length=1, max_length=200)
    privacy_level_options: list[TikTokPrivacyLevel] = Field(
        ...,
        min_length=1,
        max_length=4,
    )
    comment_disabled: bool
    duet_disabled: bool
    stitch_disabled: bool
    max_video_post_duration_sec: int = Field(..., gt=0)

    @field_validator("privacy_level_options")
    @classmethod
    def privacy_options_must_be_unique(
        cls,
        value: list[TikTokPrivacyLevel],
    ) -> list[TikTokPrivacyLevel]:
        if len(set(value)) != len(value):
            raise ValueError("TikTok privacy options must be unique")
        return value


class YouTubeChannelIdentity(StrictSchema):
    """Authenticated YouTube destination shown to and approved by the reviewer."""

    channel_id: str = Field(..., min_length=1, max_length=128)
    channel_title: str = Field(..., min_length=1, max_length=200)
    custom_url: str | None = Field(default=None, max_length=200)


class YouTubePostDisclosure(StrictSchema):
    """Per-run altered/synthetic-media decision bound to human approval."""

    contains_synthetic_media: bool
    reason: str = Field(..., min_length=1, max_length=300)


class TikTokPostConsent(StrictSchema):
    """Per-run TikTok post choices bound to the human approval digest."""

    confirmed: bool
    privacy_level: TikTokPrivacyLevel
    allow_comment: bool = False
    allow_duet: bool = False
    allow_stitch: bool = False
    commercial_content_disclosure: bool = False
    brand_organic_toggle: bool = False
    brand_content_toggle: bool = False
    ai_generated_content: bool = False

    @model_validator(mode="after")
    def validate_commercial_declaration(self) -> "TikTokPostConsent":
        has_commercial_declaration = (
            self.brand_organic_toggle or self.brand_content_toggle
        )
        if self.commercial_content_disclosure != has_commercial_declaration:
            raise ValueError(
                "TikTok commercial disclosure must match the selected declaration"
            )
        if (
            self.brand_content_toggle
            and self.privacy_level != TikTokPrivacyLevel.PUBLIC_TO_EVERYONE
        ):
            raise ValueError(
                "TikTok branded content requires PUBLIC_TO_EVERYONE privacy"
            )
        return self


class PublicationResult(StrictSchema):
    """Truthful terminal publication result, including private posts without URLs."""

    platform: Platform
    state: PublicationState = PublicationState.COMPLETED
    visibility: str = Field(..., min_length=1, max_length=50)
    publication_id: str | None = Field(default=None, min_length=1, max_length=300)
    post_id: str | None = Field(default=None, min_length=1, max_length=300)
    share_url: HttpUrl | None = None
    playlist: YouTubePlaylist | None = Field(
        default=None,
        description="Playlist the video was actually filed under, once confirmed.",
    )
    playlist_error: str | None = Field(
        default=None,
        max_length=300,
        description=(
            "Why playlist filing did not happen. A video that uploaded but could "
            "not be filed is still published, so this is reported rather than "
            "raised - but it is never reported as a success."
        ),
    )

    @model_validator(mode="after")
    def require_public_tiktok_share_url(self) -> "PublicationResult":
        if self.state is PublicationState.DRAFTED:
            # A draft has no URL because it is not a post yet, and no privacy
            # level because the creator chooses one when they publish it.
            if self.share_url is not None or self.post_id is not None:
                raise ValueError("a drafted publication cannot carry a post id or URL")
            return self
        if (
            self.platform == Platform.TIKTOK
            and self.visibility != TikTokPrivacyLevel.SELF_ONLY.value
            and self.share_url is None
        ):
            raise ValueError("public TikTok publications require a verified share URL")
        return self


class PipelineState(StrictSchema):
    """Central LangGraph state container for the full execution flow."""

    current_stage: PipelineStage = Field(
        default=PipelineStage.DISCOVERY,
        description="Current stage of the LangGraph execution flow.",
    )
    source_platform: Platform = Field(
        default=Platform.YOUTUBE_SHORTS,
        description="Platform where the Scout agent discovers source videos.",
    )
    discovery_mode: DiscoveryMode = Field(
        default=DiscoveryMode.PROFILES,
        description="Whether target_accounts are profile identifiers or tennis search queries.",
    )
    destination_platform: Platform = Field(
        ...,
        validation_alias=AliasChoices("destination_platform", "target_platform"),
        description="Platform where the approved video will be published.",
    )
    watermark_repair_attempts: int = Field(
        default=0,
        ge=0,
        le=2,
        description=(
            "Re-renders already spent repairing a watermark a reviewer reported. "
            "Bounded so a reviewer who keeps seeing a mark the repair cannot "
            "remove is told that, rather than looped indefinitely."
        ),
    )
    target_accounts: list[str] = Field(
        ...,
        min_length=0,
        max_length=25,
        description=(
            "Profile identifiers or bounded tennis search queries used by Scout; "
            "empty is valid for account-less broad YouTube discovery."
        ),
    )
    backup_accounts: list[str] = Field(
        default_factory=list,
        max_length=25,
        description=(
            "Second-tier profile identifiers tried in the same cycle only when "
            "target_accounts produce no publishable candidate. Never blended "
            "into the primary pool and never used to outrank it."
        ),
    )
    scouted_videos: list[SourceVideoAsset] = Field(
        default_factory=list,
        max_length=50,
        description="Source assets selected by the Scout agent.",
    )
    revision_round: int = Field(
        default=0,
        ge=0,
        description="Revision rounds already spent on the current review.",
    )
    # Carried as the FeedbackCategory *value* rather than the enum:
    # services.reviewer_feedback imports this module, so importing the enum
    # back would close a cycle. The revision node validates it.
    revision_reason: str | None = Field(
        default=None,
        max_length=64,
        description="Reviewer-selected rejection reason driving the revision.",
    )
    revision_feedback: str | None = Field(
        default=None,
        max_length=MAX_FEEDBACK_TEXT_LENGTH,
        description="Reviewer free text accompanying the selected reason.",
    )
    revision_route: str | None = Field(
        default=None,
        max_length=32,
        description="Graph node the planned repair re-enters.",
    )
    revision_summary: str | None = Field(
        default=None,
        max_length=200,
        description="One line telling the reviewer what the revision changed.",
    )
    excluded_source_keys: list[str] = Field(
        default_factory=list,
        max_length=50,
        description="Source keys the reviewer rejected outright during this run.",
    )
    render_source_failovers: int = Field(
        default=0,
        ge=0,
        le=5,
        description="Source replacements already spent on acquisition failures this run.",
    )
    revision_fingerprint: str | None = Field(
        default=None,
        description=(
            "Digest of the brief, metadata and render last shown to the "
            "reviewer, used to refuse re-sending an unchanged revision."
        ),
    )
    paid_scrape_started: bool | None = Field(
        default=None,
        description=(
            "Whether discovery could issue a credentialed provider request; only "
            "an explicit False settles the reserved scraper budget to zero."
        ),
    )
    backup_scrape_started: bool | None = Field(
        default=None,
        description=(
            "Whether the backup tier issued a second discovery request. The "
            "reservation covers two passes whenever backups are configured, so "
            "only an explicit False refunds the second pass at settlement."
        ),
    )
    active_brief: CreativeBrief | None = Field(
        default=None,
        description="Creative strategy currently selected for rendering.",
    )
    render_output: RenderedAsset | None = Field(
        default=None,
        description="Rendered video asset returned by the editing provider.",
    )
    approval_status: ApprovalDecision = Field(
        default=ApprovalDecision.PENDING,
        description="Human approval state for the rendered asset.",
    )
    published_urls: dict[Platform, HttpUrl] = Field(
        default_factory=dict,
        max_length=2,
        description="Backward-compatible share URLs keyed by publishing platform.",
    )
    publication_results: dict[Platform, PublicationResult] = Field(
        default_factory=dict,
        max_length=2,
        description="Typed terminal publication results, including private URL-less posts.",
    )
    optimized_metadata: dict[Platform, OptimizedMetadata] = Field(
        default_factory=dict,
        max_length=2,
        description="SEO metadata generated by the optimizer, keyed by platform.",
    )
    trend_profile: TrendMetadataProfile | None = Field(
        default=None,
        description=(
            "Bounded public metadata trend profile used by the platform optimizer."
        ),
    )
    tiktok_creator_options: TikTokCreatorOptions | None = Field(
        default=None,
        description="Latest TikTok account permissions shown at the approval gate.",
    )
    tiktok_post_consent: TikTokPostConsent | None = Field(
        default=None,
        description="Per-run TikTok choices included in the human approval digest.",
    )
    youtube_channel_identity: YouTubeChannelIdentity | None = Field(
        default=None,
        description="Authenticated YouTube channel identity shown at approval.",
    )
    youtube_post_disclosure: YouTubePostDisclosure | None = Field(
        default=None,
        description=(
            "Per-run YouTube altered/synthetic-media decision shown at approval "
            "and bound to the upload payload."
        ),
    )
    logs: list[str] = Field(
        default_factory=list,
        max_length=500,
        description="Human-readable execution notes accumulated by graph nodes.",
    )

    @property
    def target_platform(self) -> Platform:
        """Backward-compatible alias for the publishing destination platform."""

        return self.destination_platform

    @field_validator("target_accounts", "backup_accounts")
    @classmethod
    def target_accounts_must_be_unique(
        cls,
        value: list[str],
        info: ValidationInfo,
    ) -> list[str]:
        """Avoid duplicate Scout requests for the same source account."""

        field_name = info.field_name or "target_accounts"
        if any(len(account) > 200 for account in value):
            raise ValueError("target account identifiers cannot exceed 200 characters")
        normalized_accounts = [
            account.strip().casefold().lstrip("@") for account in value
        ]
        if len(set(normalized_accounts)) != len(normalized_accounts):
            raise ValueError(f"{field_name} must be unique")
        return value

    @model_validator(mode="after")
    def backup_accounts_require_a_primary_profile_tier(self) -> "PipelineState":
        """Keep the backup tier an escalation, never a discovery pool of its own.

        The CLI already rejects both shapes, but PipelineState is the
        fail-closed layer: the graph re-validates a merged payload on every
        audit transition and LangGraph replays this state on checkpoint resume,
        so a hand-built or resumed state must not be able to reach the Scout
        with backups and no primaries. With empty primaries the Scout's backup
        block fires on the first pass and the second tier silently becomes the
        only source pool that ever runs.
        """

        if not self.backup_accounts:
            return self
        if not self.target_accounts:
            raise ValueError(
                "backup_accounts requires a non-empty target_accounts; backups "
                "are an escalation tier, not a discovery source of their own"
            )
        if self.discovery_mode != DiscoveryMode.PROFILES:
            raise ValueError(
                "backup_accounts is supported only for "
                f"{DiscoveryMode.PROFILES.value} discovery, not "
                f"{self.discovery_mode.value}"
            )
        return self

    @model_validator(mode="after")
    def backup_accounts_must_not_shadow_primaries(self) -> "PipelineState":
        """Keep the two discovery tiers disjoint.

        An account listed in both tiers would be discovered twice in the same
        cycle and would let a backup masquerade as a primary, so a source is
        either always used or only used as an escalation, never both.
        """

        primary_accounts = {
            account.strip().casefold().lstrip("@") for account in self.target_accounts
        }
        overlapping = sorted(
            {
                account.strip().casefold().lstrip("@")
                for account in self.backup_accounts
                if account.strip().casefold().lstrip("@") in primary_accounts
            }
        )
        if overlapping:
            raise ValueError(
                "backup_accounts cannot repeat a primary target account: "
                + ", ".join(overlapping)
            )
        return self

    @model_validator(mode="after")
    def validate_stage_requirements(self) -> "PipelineState":
        """Ensure graph state does not advance without required handoffs."""

        if self.source_platform == self.destination_platform:
            raise ValueError("source and destination platforms must be different")
        if self.discovery_mode == DiscoveryMode.SEARCH and self.source_platform != Platform.TIKTOK:
            raise ValueError("search discovery is currently supported only for TikTok")
        if any(len(log) > 2_000 for log in self.logs):
            raise ValueError("pipeline log entries cannot exceed 2,000 characters")

        if self.current_stage in {
            PipelineStage.SCOUTED,
            PipelineStage.STRATEGY,
            PipelineStage.RENDERING,
            PipelineStage.AWAITING_APPROVAL,
            PipelineStage.APPROVED,
            PipelineStage.PUBLISHED,
        } and not self.scouted_videos:
            raise ValueError(f"{self.current_stage.value} state requires scouted_videos")

        if self.current_stage in {
            PipelineStage.STRATEGY,
            PipelineStage.RENDERING,
            PipelineStage.AWAITING_APPROVAL,
            PipelineStage.APPROVED,
            PipelineStage.PUBLISHED,
        } and self.active_brief is None:
            raise ValueError(f"{self.current_stage.value} state requires active_brief")

        if self.current_stage in {
            PipelineStage.AWAITING_APPROVAL,
            PipelineStage.APPROVED,
            PipelineStage.PUBLISHED,
        } and self.render_output is None:
            raise ValueError(f"{self.current_stage.value} state requires render_output")

        if self.current_stage in {
            PipelineStage.PUBLISHED,
        } and self.approval_status != ApprovalDecision.APPROVED:
            raise ValueError(f"{self.current_stage.value} state requires approval_status=approved")

        if self.current_stage == PipelineStage.PUBLISHED:
            result = self.publication_results.get(self.destination_platform)
            legacy_url = self.published_urls.get(self.destination_platform)
            if result is None and legacy_url is None:
                raise ValueError("published state requires a publication result")

        if self.current_stage in {
            PipelineStage.AWAITING_APPROVAL,
            PipelineStage.APPROVED,
            PipelineStage.PUBLISHED,
        } and not self.optimized_metadata:
            raise ValueError(f"{self.current_stage.value} state requires optimized_metadata")

        if (
            self.current_stage
            in {
                PipelineStage.AWAITING_APPROVAL,
                PipelineStage.APPROVED,
                PipelineStage.PUBLISHED,
            }
            and self.destination_platform == Platform.TIKTOK
            and self.tiktok_creator_options is None
        ):
            raise ValueError(
                f"{self.current_stage.value} TikTok state requires creator options"
            )

        if (
            self.current_stage
            in {
                PipelineStage.AWAITING_APPROVAL,
                PipelineStage.APPROVED,
                PipelineStage.PUBLISHED,
            }
            and self.destination_platform == Platform.TIKTOK
            and self.tiktok_post_consent is None
        ):
            raise ValueError(
                f"{self.current_stage.value} TikTok state requires per-run post consent"
            )

        if (
            self.current_stage
            in {
                PipelineStage.AWAITING_APPROVAL,
                PipelineStage.APPROVED,
                PipelineStage.PUBLISHED,
            }
            and self.destination_platform == Platform.YOUTUBE_SHORTS
            and self.youtube_channel_identity is None
        ):
            raise ValueError(
                f"{self.current_stage.value} YouTube state requires channel identity"
            )
        if (
            self.current_stage
            in {
                PipelineStage.AWAITING_APPROVAL,
                PipelineStage.APPROVED,
                PipelineStage.PUBLISHED,
            }
            and self.destination_platform == Platform.YOUTUBE_SHORTS
            and self.youtube_post_disclosure is None
        ):
            raise ValueError(
                f"{self.current_stage.value} YouTube state requires a per-run "
                "synthetic-media disclosure decision"
            )

        for platform, result in self.publication_results.items():
            if result.platform != platform:
                raise ValueError("publication result platform must match its mapping key")

        return self


def revision_fingerprint(
    *,
    brief: dict | None,
    metadata: dict | None,
    content_sha256: str,
) -> str:
    """Digest what the reviewer was shown, so an unchanged revision is detectable.

    A revision that returns the same brief, the same metadata and the same render
    is not a revision. Sending it back would spend a round and the reviewer's
    attention on a video they cannot tell from the one they just rejected, so the
    loop compares this digest and refuses rather than trusting each repair to
    police itself.

    Key order is not content, so the payload is serialised sorted; otherwise a
    reserialisation would read as a change and wave a no-op through.
    """

    payload = json.dumps(
        {"brief": brief, "metadata": metadata, "content_sha256": content_sha256},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
