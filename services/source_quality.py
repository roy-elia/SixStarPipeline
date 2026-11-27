"""Source candidate quality filters and ranking helpers."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Sequence
from urllib.parse import urlsplit, urlunsplit

from models import (
    MAX_TARGET_RENDER_SECONDS,
    MIN_ACCEPTABLE_SOURCE_SECONDS,
    MIN_TARGET_RENDER_SECONDS,
    PREFERRED_TARGET_RENDER_SECONDS,
    Platform,
    SOURCE_END_TOLERANCE_SECONDS,
    SourceVideoAsset,
    admits_edit_format,
)


FUTURE_DATING_TOLERANCE_SECONDS = 86_400.0

_AGE_OK = "ok"
_AGE_TOO_YOUNG = "too_young"
_AGE_TOO_OLD = "too_old"


def minimum_source_view_count(platform: Platform, settings: Any) -> int:
    """Return the source-platform floor for the route represented by a candidate."""

    override_name = (
        "tiktok_to_youtube_min_source_view_count"
        if platform == Platform.TIKTOK
        else "youtube_to_tiktok_min_source_view_count"
    )
    override = getattr(settings, override_name, None)
    return int(settings.min_source_view_count if override is None else override)


# Six Star reposts GTA 6 gameplay. These vocabularies score provider captions
# and hashtags; they replaced the tennis ones this fork started from. Caption
# text is weak evidence, so the scores rank candidates and decide whether a
# profile is still posting GTA gameplay at all; Telegram review is the filter
# that decides what is published.

# The game itself. Named "player" terms because the scoring shape is inherited.
PLAYER_TERMS = (
    "gta",
    "gta6",
    "gta 6",
    "gtavi",
    "gta vi",
    "grand theft auto",
    "grandtheftauto6",
    "vice city",
    "leonida",
)

ACTION_TERMS = (
    "gameplay",
    "chase",
    "chases",
    "police chase",
    "cops",
    "police",
    "wanted level",
    "crash",
    "crashes",
    "explosion",
    "stunt",
    "stunts",
    "jump",
    "flip",
    "drift",
    "race",
    "getaway",
    "escape",
    "shootout",
    "robbery",
    "heist",
    "ragdoll",
    "physics",
    "npc",
    "npcs",
    "boat",
    "plane",
    "helicopter",
    "motorcycle",
    "car",
)

HIGH_STAKES_TERMS = (
    "6 stars",
    "six stars",
    "5 stars",
    "five stars",
    "wanted level",
    "got away",
    "close call",
)

HUMAN_PAYOFF_TERMS = (
    "reaction",
    "funny",
    "lol",
    "wasted",
    "busted",
    "fail",
    "fails",
    "npc reaction",
)

VIRAL_MOMENT_TERMS = (
    "insane",
    "crazy",
    "ridiculous",
    "impossible",
    "unreal",
    "clutch",
    "epic",
    "realistic",
    "details",
    "glitch",
    "bug",
    "easter egg",
)

WEAK_CONTENT_TERMS = (
    "edit",
    "aep",
    "velocity",
    "cc",
    "shake",
    "amv",
    "capcut",
    "slideshow",
    "status",
    "wallpaper",
)

LOW_ACTION_TERMS = (
    "news",
    "interview",
    "review",
    "price",
    "preorder",
    "pre-order",
    "unboxing",
    "menu",
    "loading screen",
)

PREEDITED_FORMAT_TERMS = (
    "ranking",
    "ranked",
    "countdown",
    "top 3",
    "top three",
    "top 5",
    "top five",
    "top 10",
    "top ten",
    "compilation",
)

# Rockstar's published video policy has isolated cinematics, story spoilers,
# endings, leaked or pre-release footage and mod-menu or cheat footage taken
# down, and AI-made "gameplay" is not the game. A caption that says any of
# these rejects the candidate before anything is downloaded. It is a floor,
# not the whole check: a clip that does not say so still goes to human review.
CONTENT_POLICY_REJECT_TERMS = (
    "cutscene",
    "cutscenes",
    "cinematic",
    "ending",
    "endings",
    "true ending",
    "spoiler",
    "spoilers",
    "final mission",
    "story mission",
    "leak",
    "leaked",
    "leaks",
    "gta6leak",
    "trailer",
    "trailer 3",
    "mod menu",
    "modded",
    "mods",
    "cheat",
    "cheats",
    "hack",
    "ai generated",
    "ai video",
    "made with ai",
    "concept",
    "fan made",
    "fanmade",
    "fake",
    "roblox",
)


# Six Star posts GTA 6 only. Older GTA footage is the commonest impostor: GTA 5
# and GTA Online clips still circulate under GTA 6 hashtags. A caption that
# names an older GTA, GTA Online, GTA RP/FiveM or a GTA 5 location is rejected
# before download. The first candidate the owner reviewed (2026-11-24) looked
# like GTA 5, which is why this list exists.
_OLDER_GTA_PATTERN = re.compile(
    r"(?<![a-z0-9])(?:gta|grand ?theft ?auto) ?(?:5(?![0-9])|v(?![a-z0-9]))"
    r"|(?<![a-z0-9])(?:gta|grand ?theft ?auto) ?(?:4|iv|san ?andreas)(?![a-z0-9])"
)
OLDER_GTA_TERMS = (
    "gta online",
    "gtaonline",
    "gta rp",
    "gtarp",
    "fivem",
    "los santos",
    "lossantos",
    "blaine county",
    "sandy shores",
    "paleto bay",
)

# Positive evidence the clip is GTA 6: the game named with its number, or a
# place only GTA 6 has. "Vice City" alone is not enough (it is also a 2002
# game). Hashtags such as #gta6gameplay count; "gta video" does not.
_GTA6_PATTERN = re.compile(
    r"(?<![a-z0-9])(?:gta|grand ?theft ?auto) ?(?:6(?![0-9])|vi(?![a-z0-9]))"
)
GTA6_ONLY_TERMS = ("leonida",)


def source_names_older_gta(video: SourceVideoAsset) -> bool:
    """Whether the caption names GTA 5, GTA Online or another older GTA."""

    text = _normal_text(video.raw_transcript)
    return _OLDER_GTA_PATTERN.search(text) is not None or any(
        _contains_term(text, term) for term in OLDER_GTA_TERMS
    )


def source_names_gta6(video: SourceVideoAsset) -> bool:
    """Whether the caption says the clip is GTA 6."""

    text = _normal_text(video.raw_transcript)
    return _GTA6_PATTERN.search(text) is not None or any(
        _contains_term(text, term) for term in GTA6_ONLY_TERMS
    )


def filter_source_quality(
    videos: Sequence[SourceVideoAsset],
    *,
    settings: Any,
    allow_mineable_long_sources: bool = False,
    allow_stale_sources: bool = False,
    allow_recent_sources: bool = False,
    primary_accounts: Sequence[str] = (),
    stats: dict[str, int] | None = None,
) -> tuple[list[SourceVideoAsset], list[str]]:
    """Drop source candidates that are known to be too weak for auto-posting.

    ``primary_accounts`` names the PRIMARY (first-tier) source accounts for this
    route. It only matters when PRIMARY_SOURCE_IGNORES_MAX_AGE is set, which
    exempts those accounts' back catalogue from the recency ceiling. The
    exemption follows the uploading account rather than the discovery pool, so a
    backup-tier or search-discovered candidate keeps the ceiling unless a
    primary account uploaded it.

    The two age exemptions are deliberately separate knobs.
    ``allow_stale_sources`` lifts the MAX_SOURCE_AGE_DAYS ceiling, and
    ``allow_recent_sources`` lifts the SOURCE_MIN_AGE_DAYS hold. The same-moment
    replacement and official-alternative paths need the second one: they look
    for official footage of a moment a branded source just posted, so the
    material is frequently brand new, and holding it for a week would disable
    clean-source substitution outright. Nothing is being reposted from the
    creator in those paths, so the "do not look like an instant copycat"
    schedule does not apply to them.
    """

    filtered, duplicate_count = deduplicate_sources(videos)
    logs: list[str] = []
    if duplicate_count:
        logs.append(f"Filtered {duplicate_count} duplicate source candidates.")

    view_rejections: dict[tuple[Platform, int], int] = {}
    view_qualified: list[SourceVideoAsset] = []
    for video in filtered:
        min_views = minimum_source_view_count(video.platform, settings)
        if min_views > 0 and video.view_count < min_views:
            key = (video.platform, min_views)
            view_rejections[key] = view_rejections.get(key, 0) + 1
        else:
            view_qualified.append(video)
    filtered = view_qualified
    grouped_rejections = sorted(
        view_rejections.items(), key=lambda item: item[0][0].value
    )
    for (platform, min_views), count in grouped_rejections:
        platform_label = f" {platform.value}" if len(grouped_rejections) > 1 else ""
        logs.append(
            f"Filtered {count}{platform_label} candidates below {min_views:,} views."
        )

    before_policy_count = len(filtered)
    filtered = [video for video in filtered if not source_violates_content_policy(video)]
    if before_policy_count != len(filtered):
        logs.append(
            f"Filtered {before_policy_count - len(filtered)} candidates whose caption "
            "names cutscenes, spoilers, leaks, trailers, mods or AI footage."
        )

    before_older_count = len(filtered)
    filtered = [video for video in filtered if not source_names_older_gta(video)]
    if before_older_count != len(filtered):
        logs.append(
            f"Filtered {before_older_count - len(filtered)} candidates whose caption "
            "names GTA 5, GTA Online or another older GTA."
        )

    if getattr(settings, "source_require_gta6_mention", False):
        before_gta6_count = len(filtered)
        filtered = [video for video in filtered if source_names_gta6(video)]
        if before_gta6_count != len(filtered):
            logs.append(
                f"Filtered {before_gta6_count - len(filtered)} candidates whose "
                "caption does not say GTA 6."
            )

    # Sparse social titles are weak evidence. When frame-level vision is required,
    # let that hard gate decide instead of discarding valid points by title alone.
    min_action_score = (
        0
        if settings.source_vision_required
        else int(settings.min_source_action_score)
    )
    if min_action_score > 0:
        before_action_count = len(filtered)
        filtered = [
            video
            for video in filtered
            if source_content_score(video) >= min_action_score
        ]
        if before_action_count != len(filtered):
            logs.append(
                f"Filtered {before_action_count - len(filtered)} candidates without "
                "strong GTA gameplay signals."
            )

    if settings.reject_preedited_source_formats:
        before_preedited_count = len(filtered)
        filtered = [
            video for video in filtered if not source_looks_preedited(video)
        ]
        if before_preedited_count != len(filtered):
            logs.append(
                f"Filtered {before_preedited_count - len(filtered)} pre-edited "
                "ranking, countdown, or compilation sources."
            )

    min_engagement_rate = float(settings.min_source_weighted_engagement_rate)
    if min_engagement_rate > 0:
        before_engagement_count = len(filtered)
        filtered = [
            video
            for video in filtered
            if not _engagement_metrics_are_reported(video)
            or video.weighted_engagement_rate >= min_engagement_rate
        ]
        if before_engagement_count != len(filtered):
            logs.append(
                f"Filtered {before_engagement_count - len(filtered)} candidates below "
                f"the {min_engagement_rate:.1%} weighted engagement threshold."
            )

    before_duration_count = len(filtered)
    maximum_duration = (
        float(settings.source_segment_max_duration_seconds)
        if allow_mineable_long_sources
        else float(settings.max_source_duration_seconds)
    )
    filtered = [
        video
        for video in filtered
        if _duration_is_allowed(
            video.duration_seconds,
            min_seconds=float(settings.min_source_duration_seconds),
            max_seconds=maximum_duration,
        )
    ]
    if before_duration_count != len(filtered):
        logs.append(
            f"Filtered {before_duration_count - len(filtered)} candidates outside "
            f"{settings.min_source_duration_seconds:g}-"
            f"{maximum_duration:g}s "
            f"{'mineable' if allow_mineable_long_sources else 'source'} duration."
        )

    enforce_ceiling = not allow_stale_sources
    min_age_days = (
        0.0
        if (allow_stale_sources or allow_recent_sources)
        else float(getattr(settings, "source_min_age_days", 0.0) or 0.0)
    )
    if enforce_ceiling or min_age_days > 0:
        max_age_days = float(settings.max_source_age_days)
        primary_exempt_from_ceiling = bool(
            getattr(settings, "primary_source_ignores_max_age", False)
        )
        primary_account_set = (
            normalize_account_name_set(primary_accounts)
            if primary_exempt_from_ceiling
            else frozenset()
        )
        aged: list[SourceVideoAsset] = []
        too_young_count = 0
        too_old_count = 0
        for video in filtered:
            is_exempt_primary = (
                normalize_account_name(video.origin_account) in primary_account_set
            )
            verdict = _publication_age_verdict(
                video.published_at,
                min_age_days=min_age_days,
                max_age_days=(
                    None
                    if (is_exempt_primary or not enforce_ceiling)
                    else max_age_days
                ),
            )
            if verdict == _AGE_OK:
                aged.append(video)
            elif verdict == _AGE_TOO_YOUNG:
                too_young_count += 1
            else:
                too_old_count += 1
        filtered = aged
        if too_old_count:
            logs.append(
                f"Filtered {too_old_count} candidates older than "
                f"{settings.max_source_age_days} days or future-dated."
            )
        if stats is not None:
            stats["held_by_age"] = too_young_count
        if too_young_count:
            logs.append(
                f"Held {too_young_count} source(s) younger than {min_age_days:g} "
                "days by the source age schedule."
            )

    analyzed_count = len(filtered)
    filtered = [
        video
        for video in filtered
        if video.media_analysis is None
        or video.media_analysis.quality_score >= settings.source_analysis_min_score
    ]
    if analyzed_count != len(filtered):
        logs.append(
            f"Filtered {analyzed_count - len(filtered)} candidates below the local "
            "media quality threshold."
        )

    if settings.source_vision_required:
        before_vision_count = len(filtered)
        filtered = [
            video
            for video in filtered
            if video.media_analysis is None
            or (
                video.media_analysis.visual_assessment is not None
                and (
                    video.media_analysis.visual_assessment.active_point_visible
                    or admits_edit_format(
                        video.media_analysis.visual_assessment,
                        enabled=getattr(
                            settings, "source_vision_admit_edit_formats", False
                        ),
                    )
                )
            )
        ]
        if before_vision_count != len(filtered):
            logs.append(
                f"Filtered {before_vision_count - len(filtered)} candidates without "
                "vision-confirmed active tennis points."
            )

    return filtered, logs


def is_preferred_source_account(video: SourceVideoAsset, *, settings: Any) -> bool:
    """Whether this candidate came from an account the operator favours.

    Normalized the same way every other account comparison in the codebase is,
    so '@Handle' and 'handle' are one account here too.
    """

    preferred = getattr(settings, "preferred_source_accounts", frozenset())
    if not preferred:
        return False
    return video.origin_account.strip().casefold().lstrip("@") in preferred


def source_quality_sort_key(
    video: SourceVideoAsset,
    *,
    settings: Any,
) -> tuple[float, ...]:
    """Return a ranking tuple that favors viral-caliber, edit-friendly sources."""

    preferred_views = float(video.view_count >= settings.preferred_source_view_count)
    preferred_account = float(is_preferred_source_account(video, settings=settings))
    analysis_present = float(video.media_analysis is not None)
    media_quality = (
        float(video.media_analysis.quality_score)
        if video.media_analysis is not None
        else 0.0
    )
    known_renderable_duration = float(
        video.duration_seconds is not None
        and video.duration_seconds
        >= PREFERRED_TARGET_RENDER_SECONDS - SOURCE_END_TOLERANCE_SECONDS
    )
    return (
        analysis_present,
        known_renderable_duration,
        source_viral_potential_score(video, settings=settings),
        float(_duration_fit_rank(video.duration_seconds)),
        media_quality,
        # Origin account, below every per-video signal above and above the
        # engagement tail below. Retention is a property the digest measures per
        # account, not per clip, so it belongs where it separates candidates the
        # per-clip signals already called equal - never where it would promote a
        # visibly worse one.
        preferred_account,
        min(video.weighted_engagement_rate, 1.0),
        _view_velocity_rank(video),
        preferred_views,
        float(video.engagement_score + (video.like_count * 3)),
        float(video.view_count),
    )


def source_viral_potential_score(
    video: SourceVideoAsset,
    *,
    settings: Any,
) -> float:
    """Score observable short-form signals without claiming to predict virality."""

    text = _normal_text(
        " ".join((video.origin_account, video.audio_id, video.raw_transcript))
    )
    preferred_views = max(1, int(settings.preferred_source_view_count))
    momentum = min(20.0, (video.view_count / preferred_views) * 15.0)
    if video.published_at is not None:
        momentum += min(5.0, _view_velocity_rank(video) / 50_000.0)

    stakes = min(
        20.0,
        8.0 * sum(_contains_term(text, term) for term in HIGH_STAKES_TERMS),
    )
    unusual_terms = (
        "stunt",
        "flip",
        "ragdoll",
        "physics",
        "impossible",
        "unreal",
        "glitch",
        "easter egg",
        "close call",
    )
    unusual_action = min(
        15.0,
        5.0 * sum(_contains_term(text, term) for term in unusual_terms),
    )
    human_payoff = min(
        15.0,
        4.0 * sum(_contains_term(text, term) for term in HUMAN_PAYOFF_TERMS),
    )
    content_score = source_content_score(video)
    hook_and_completeness = 10.0 if content_score >= 7 else 6.0 if content_score >= 3 else 0.0
    vertical_fit = 5.0
    if video.source_width and video.source_height:
        vertical_fit = 10.0 if video.source_height >= video.source_width else 7.0
    novelty = min(
        5.0,
        2.0 * sum(_contains_term(text, term) for term in VIRAL_MOMENT_TERMS),
    )

    assessment = (
        video.media_analysis.visual_assessment if video.media_analysis is not None else None
    )
    if assessment is not None:
        unusual_action = max(unusual_action, assessment.action_score * 1.5)
        hook_and_completeness = max(
            hook_and_completeness,
            assessment.viral_moment_score,
        )
        vertical_fit = float(assessment.vertical_fit_score)
        if not assessment.active_point_visible:
            hook_and_completeness = 0.0

    return round(
        min(
            100.0,
            momentum
            + stakes
            + unusual_action
            + human_payoff
            + hook_and_completeness
            + vertical_fit
            + novelty,
        ),
        2,
    )


def source_content_score(video: SourceVideoAsset) -> int:
    """Score whether caption metadata suggests a GTA 6 gameplay moment."""

    text = _normal_text(
        " ".join(
            [
                video.origin_account,
                video.audio_id,
                video.raw_transcript,
            ]
        )
    )
    score = 0
    score += sum(1 for term in PLAYER_TERMS if _contains_term(text, term))
    score += 3 * sum(1 for term in ACTION_TERMS if _contains_term(text, term))
    score += 4 * sum(1 for term in HIGH_STAKES_TERMS if _contains_term(text, term))
    score += 2 * sum(1 for term in HUMAN_PAYOFF_TERMS if _contains_term(text, term))
    score += sum(1 for term in VIRAL_MOMENT_TERMS if _contains_term(text, term))
    score -= 2 * sum(1 for term in LOW_ACTION_TERMS if _contains_term(text, term))

    weak_only = (
        score == 0
        and any(_contains_term(text, term) for term in WEAK_CONTENT_TERMS)
    )
    if weak_only:
        return -1
    return score


def banned_topic_terms(text: str) -> tuple[str, ...]:
    """Policy terms (cutscenes, spoilers, leaks, mods, AI fakes) named in ``text``."""

    normal = _normal_text(text)
    return tuple(
        term for term in CONTENT_POLICY_REJECT_TERMS if _contains_term(normal, term)
    )


def source_violates_content_policy(video: SourceVideoAsset) -> bool:
    """Whether the provider caption names footage the channel must not repost."""

    return bool(banned_topic_terms(video.raw_transcript))


def source_looks_preedited(video: SourceVideoAsset) -> bool:
    """Detect source titles that imply persistent baked ranking/list graphics."""

    text = _normal_text(video.raw_transcript)
    return any(_contains_term(text, term) for term in PREEDITED_FORMAT_TERMS)


def deduplicate_sources(
    videos: Sequence[SourceVideoAsset],
) -> tuple[list[SourceVideoAsset], int]:
    """Keep the strongest record for each stable platform source identity."""

    best_by_key: dict[str, SourceVideoAsset] = {}
    for video in videos:
        key = canonical_source_key(video)
        current = best_by_key.get(key)
        if current is None or _raw_popularity(video) > _raw_popularity(current):
            best_by_key[key] = video
    unique = list(best_by_key.values())
    return unique, len(videos) - len(unique)


def canonical_source_key(video: SourceVideoAsset) -> str:
    """Return a query-insensitive source key for caching and deduplication."""

    if video.source_id:
        return f"{video.platform.value}:{video.source_id.casefold()}"
    parsed = urlsplit(str(video.video_url))
    canonical_url = urlunsplit(
        (parsed.scheme.casefold(), parsed.netloc.casefold(), parsed.path.rstrip("/"), "", "")
    )
    return f"{video.platform.value}:{canonical_url}"


def _raw_popularity(video: SourceVideoAsset) -> tuple[int, int]:
    return video.engagement_score + (video.like_count * 3), video.view_count


def _engagement_metrics_are_reported(video: SourceVideoAsset) -> bool:
    return any(
        (
            video.like_count,
            video.comment_count,
            video.share_count,
            video.save_count,
        )
    )


def _view_velocity_rank(video: SourceVideoAsset) -> float:
    if video.published_at is None:
        return 0.0
    published_at = video.published_at
    if published_at.tzinfo is None:
        published_at = published_at.replace(tzinfo=timezone.utc)
    age_hours = max(
        1.0,
        (datetime.now(timezone.utc) - published_at.astimezone(timezone.utc)).total_seconds()
        / 3600.0,
    )
    return min(video.view_count / age_hours, 1_000_000.0)


def _duration_is_allowed(
    duration_seconds: float | None,
    *,
    min_seconds: float,
    max_seconds: float,
) -> bool:
    """Accept unknown durations, but reject known clips outside the target band."""

    if duration_seconds is None:
        return True
    return (
        min_seconds - SOURCE_END_TOLERANCE_SECONDS
        <= duration_seconds
        <= max_seconds + SOURCE_END_TOLERANCE_SECONDS
    )


def _publication_age_verdict(
    published_at: datetime | None,
    *,
    min_age_days: float,
    max_age_days: float | None,
) -> str:
    """Classify a candidate against the configured publication-age window.

    ``max_age_days`` of ``None`` drops the recency ceiling for this candidate,
    which is how a PRIMARY account's back catalogue stays eligible.

    An unknown publication date is accepted against the ceiling, exactly as it
    always has been: accepting an over-old clip is a quality matter. The floor
    is different. It exists to stop the pipeline reposting a source the moment
    it appears, so a missing timestamp must not silently switch that schedule
    off -- an undated candidate is held rather than admitted.
    """

    if published_at is None:
        return _AGE_TOO_YOUNG if min_age_days > 0 else _AGE_OK
    normalized = (
        published_at
        if published_at.tzinfo is not None
        else published_at.replace(tzinfo=timezone.utc)
    ).astimezone(timezone.utc)
    now = datetime.now(timezone.utc)
    age_seconds = (now - normalized).total_seconds()
    # With no minimum configured, keep the historical one-day tolerance for
    # providers that stamp a source slightly in the future.
    floor_seconds = (
        min_age_days * 86_400.0 if min_age_days > 0 else -FUTURE_DATING_TOLERANCE_SECONDS
    )
    if age_seconds < floor_seconds:
        return _AGE_TOO_YOUNG if min_age_days > 0 else _AGE_TOO_OLD
    if max_age_days is not None and age_seconds > max_age_days * 86_400.0:
        return _AGE_TOO_OLD
    return _AGE_OK


def normalize_account_name(account: str) -> str:
    """Normalise a handle the way the rest of the codebase compares them."""

    # Strip before removing the '@': leading whitespace would otherwise block
    # the prefix removal, and a trailing strip cannot recover it.
    return account.strip().casefold().lstrip("@")


def normalize_account_name_set(accounts: Sequence[str]) -> frozenset[str]:
    """Return the comparable form of a tier's account handles."""

    return frozenset(
        normalized
        for normalized in (normalize_account_name(account) for account in accounts)
        if normalized
    )


def _duration_fit_rank(duration_seconds: float | None) -> int:
    """Prefer 30-45s sources while retaining the 20-30s rescue tier."""

    if duration_seconds is None:
        return 0
    if (
        PREFERRED_TARGET_RENDER_SECONDS
        <= duration_seconds
        <= MAX_TARGET_RENDER_SECONDS
    ):
        return 3
    if duration_seconds >= MIN_TARGET_RENDER_SECONDS:
        return 2
    if duration_seconds >= MIN_ACCEPTABLE_SOURCE_SECONDS:
        return 1
    return 0


def _normal_text(text: str) -> str:
    return re.sub(r"\s+", " ", text.casefold()).strip()


def _contains_term(text: str, term: str) -> bool:
    pattern = r"(?<![a-z0-9])" + re.escape(term.casefold()) + r"(?![a-z0-9])"
    return re.search(pattern, text) is not None
