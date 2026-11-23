"""Source quality filter tests."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from config import Settings
from models import Platform, SourceVideoAsset
from services.source_quality import (
    filter_source_quality,
    is_preferred_source_account,
    normalize_account_name,
    source_content_score,
    source_looks_preedited,
    source_quality_sort_key,
    source_viral_potential_score,
)


def _settings(**overrides) -> Settings:
    return Settings(
        mock_mode=True,
        min_source_view_count=100_000,
        preferred_source_view_count=500_000,
        min_source_action_score=3,
        min_source_duration_seconds=30,
        max_source_duration_seconds=90,
        _env_file=None,
        **overrides,
    )


def _source(
    *,
    url_id: str,
    views: int,
    likes: int = 20_000,
    duration: float | None = 36,
    transcript: str = "Average Djokovic vs Alcaraz Rally.",
    account: str = "example_creator_j",
) -> SourceVideoAsset:
    return SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account=account,
        video_url=f"https://www.youtube.com/shorts/{url_id}",
        duration_seconds=duration,
        view_count=views,
        like_count=likes,
        comment_count=100,
        save_count=250,
        audio_id=url_id,
        raw_transcript=transcript,
    )


def test_filter_source_quality_rejects_low_view_and_short_known_sources() -> None:
    settings = _settings()
    videos = [
        _source(url_id="low-views", views=50_000, duration=36),
        _source(url_id="too-short", views=900_000, duration=17),
        _source(url_id="benchmark", views=528_892, likes=9_271, duration=36),
    ]

    filtered, logs = filter_source_quality(videos, settings=settings)

    assert [video.audio_id for video in filtered] == ["benchmark"]
    assert logs == [
        "Filtered 1 candidates below 100,000 views.",
        "Filtered 1 candidates outside 30-90s source duration.",
    ]


def test_view_floor_is_route_specific_with_global_fallback() -> None:
    settings = _settings(
        tiktok_to_youtube_min_source_view_count=15_000,
        youtube_to_tiktok_min_source_view_count=0,
    )
    youtube = _source(url_id="youtube", views=10_000)
    tiktok = _source(url_id="tiktok", views=10_000).model_copy(
        update={
            "platform": Platform.TIKTOK,
            "video_url": "https://www.tiktok.com/@example_creator_j/video/123456",
        }
    )

    filtered, logs = filter_source_quality([youtube, tiktok], settings=settings)

    assert filtered == [youtube]
    assert logs == ["Filtered 1 candidates below 15,000 views."]


def test_source_quality_sort_key_prefers_edit_friendly_duration() -> None:
    settings = _settings()
    unknown_duration = _source(
        url_id="unknown-duration",
        views=900_000,
        likes=20_000,
        duration=None,
    )
    benchmark_shape = _source(
        url_id="benchmark-shape",
        views=528_892,
        likes=9_271,
        duration=36,
    )

    ranked = sorted(
        [unknown_duration, benchmark_shape],
        key=lambda video: source_quality_sort_key(video, settings=settings),
        reverse=True,
    )

    assert ranked[0].audio_id == "benchmark-shape"


def test_source_quality_prefers_normal_duration_over_short_rescue() -> None:
    settings = _settings()
    normal = _source(url_id="normal", views=500_000, duration=35)
    short_rescue = _source(
        url_id="short-rescue",
        views=10_000_000,
        likes=1_000_000,
        duration=25,
    )

    ranked = sorted(
        [short_rescue, normal],
        key=lambda video: source_quality_sort_key(video, settings=settings),
        reverse=True,
    )

    assert ranked == [normal, short_rescue]


def test_source_quality_sort_key_prefers_strong_trimmable_rally() -> None:
    settings = _settings()
    exact_but_weak = _source(
        url_id="exact-weak",
        views=150_000,
        duration=35,
        transcript="Carlos Alcaraz clip.",
    )
    long_rally = _source(
        url_id="long-rally",
        views=600_000,
        duration=63,
        transcript="Sinner finishes a 46-shot rally with an unreal winner.",
    )

    ranked = sorted(
        [exact_but_weak, long_rally],
        key=lambda video: source_quality_sort_key(video, settings=settings),
        reverse=True,
    )

    assert ranked[0] == long_rally


def test_source_filter_tolerates_subframe_duration_rounding() -> None:
    candidate = _source(
        url_id="rounded-duration",
        views=500_000,
        duration=29.91,
    )

    filtered, logs = filter_source_quality([candidate], settings=_settings())

    assert filtered == [candidate]
    assert not any("source duration" in log for log in logs)


def test_long_source_is_admitted_only_for_local_segment_mining() -> None:
    long_source = _source(
        url_id="long-highlight",
        views=900_000,
        duration=360,
        transcript="Alcaraz and Sinner trade match-point rallies.",
    )
    settings = _settings().model_copy(
        update={"source_segment_max_duration_seconds": 720}
    )

    normal, normal_logs = filter_source_quality([long_source], settings=settings)
    mineable, mining_logs = filter_source_quality(
        [long_source],
        settings=settings,
        allow_mineable_long_sources=True,
    )

    assert normal == []
    assert normal_logs[-1] == "Filtered 1 candidates outside 30-90s source duration."
    assert mineable == [long_source]
    assert not any("duration" in log for log in mining_logs)


def test_stale_source_bypass_is_explicit_for_verified_replacement_only() -> None:
    old_official = _source(
        url_id="old-official",
        views=900_000,
        duration=36,
    ).model_copy(
        update={"published_at": datetime(2023, 8, 13, tzinfo=timezone.utc)}
    )

    normal, normal_logs = filter_source_quality(
        [old_official],
        settings=_settings(),
    )
    verified, verified_logs = filter_source_quality(
        [old_official],
        settings=_settings(),
        allow_stale_sources=True,
    )

    assert normal == []
    assert any("older than" in log for log in normal_logs)
    assert verified == [old_official]
    assert not any("older than" in log for log in verified_logs)


def test_filter_source_quality_rejects_generic_edit_without_tennis_action() -> None:
    settings = _settings()
    generic_edit = _source(
        url_id="generic-edit",
        views=800_000,
        likes=20_000,
        duration=36,
        transcript="Alcaraz AEP velocity edit.",
    )
    rally = _source(
        url_id="rally",
        views=528_892,
        likes=9_271,
        duration=36,
        transcript="Average Djokovic vs Alcaraz Rally.",
    )

    filtered, logs = filter_source_quality([generic_edit, rally], settings=settings)

    assert [video.audio_id for video in filtered] == ["rally"]
    assert logs == ["Filtered 1 candidates without strong tennis action signals."]


def test_source_content_score_rewards_actual_point_language() -> None:
    rally = _source(
        url_id="rally",
        views=528_892,
        transcript="Average Djokovic vs Alcaraz Rally.",
    )
    plain_edit = _source(
        url_id="plain-edit",
        views=900_000,
        transcript="Alcaraz AEP edit.",
    )

    assert source_content_score(rally) >= 3
    assert source_content_score(plain_edit) < 3


def test_required_vision_bypasses_sparse_title_keyword_gate() -> None:
    settings = _settings().model_copy(update={"source_vision_required": True})
    sparse = _source(
        url_id="sparse-title",
        views=500_000,
        transcript="Carlos Alcaraz",
    )

    filtered, logs = filter_source_quality([sparse], settings=settings)

    assert filtered == [sparse]
    assert not any("action signals" in log for log in logs)


def test_source_content_score_recognizes_plural_action_titles() -> None:
    points = _source(
        url_id="points",
        views=500_000,
        transcript="Top 5 craziest Sincaraz points.",
    )

    assert source_content_score(points) >= 3


def test_required_vision_does_not_reject_before_local_analysis() -> None:
    settings = _settings().model_copy(
        update={"source_vision_enabled": True, "source_vision_required": True}
    )
    candidate = _source(
        url_id="pending-vision",
        views=500_000,
        transcript="Sinner wins a long rally with a passing shot.",
    )

    filtered, logs = filter_source_quality([candidate], settings=settings)

    assert filtered == [candidate]
    assert not any("vision-confirmed" in log for log in logs)


def test_preedited_ranking_source_is_rejected_before_download() -> None:
    ranking = _source(
        url_id="ranking",
        views=500_000,
        transcript="Ranking the top 5 craziest Sincaraz points.",
    )

    filtered, logs = filter_source_quality([ranking], settings=_settings())

    assert source_looks_preedited(ranking) is True
    assert filtered == []
    assert logs == [
        "Filtered 1 pre-edited ranking, countdown, or compilation sources."
    ]


def test_viral_score_rewards_stakes_and_unusual_visible_action_signals() -> None:
    routine = _source(
        url_id="routine",
        views=600_000,
        transcript="Alcaraz forehand during a rally.",
    )
    complete_moment = _source(
        url_id="complete",
        views=600_000,
        transcript=(
            "Championship point: Alcaraz saves match point with an impossible "
            "diving volley and the crowd erupts in celebration."
        ),
    )

    assert source_viral_potential_score(
        complete_moment,
        settings=_settings(),
    ) > source_viral_potential_score(routine, settings=_settings())


def _aged_source(
    *,
    url_id: str,
    account: str,
    age_days: float,
) -> SourceVideoAsset:
    """A source that passes every non-age gate, published ``age_days`` ago."""

    return SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account=account,
        video_url=f"https://www.youtube.com/shorts/{url_id}",
        source_id=url_id,
        duration_seconds=36,
        view_count=600_000,
        like_count=25_000,
        comment_count=800,
        save_count=250,
        audio_id=url_id,
        raw_transcript="Alcaraz saves match point with an unreal passing shot winner.",
        published_at=datetime.now(timezone.utc) - timedelta(days=age_days),
    )


def test_source_min_age_holds_a_freshly_posted_candidate() -> None:
    """The operator posts on a deliberate schedule, not the instant a source lands."""

    settings = _settings().model_copy(update={"source_min_age_days": 7.0})
    fresh = _aged_source(url_id="fresh", account="example_creator_j", age_days=2)
    ripe = _aged_source(url_id="ripe", account="example_creator_j", age_days=9)

    filtered, logs = filter_source_quality([fresh, ripe], settings=settings)

    assert [video.source_id for video in filtered] == ["ripe"]
    # B5: an operator reading the scout logs can see why it was held back.
    assert any("Held 1 source(s) younger than 7 days" in log for log in logs)


def test_default_min_age_keeps_the_historical_future_dating_tolerance() -> None:
    """SOURCE_MIN_AGE_DAYS=0 must not change behaviour for anybody."""

    settings = _settings()
    slightly_future = _aged_source(
        url_id="future",
        account="example_creator_j",
        age_days=-0.5,
    )
    far_future = _aged_source(url_id="far-future", account="example_creator_j", age_days=-5)

    filtered, logs = filter_source_quality(
        [slightly_future, far_future],
        settings=settings,
    )

    assert [video.source_id for video in filtered] == ["future"]
    assert any("future-dated" in log for log in logs)
    assert not any("Held" in log for log in logs)


def test_primary_back_catalogue_is_exempt_from_the_ceiling_but_backups_are_not() -> None:
    """The primary tier's back catalogue is fair game; the backup tier is not."""

    settings = _settings().model_copy(
        update={
            "max_source_age_days": 90,
            "primary_source_ignores_max_age": True,
        }
    )
    old_primary = _aged_source(url_id="old-primary", account="example_creator_b", age_days=200)
    old_backup = _aged_source(url_id="old-backup", account="example_creator_d", age_days=200)

    filtered, logs = filter_source_quality(
        [old_primary, old_backup],
        settings=settings,
        primary_accounts=["example_creator_b"],
    )

    assert [video.source_id for video in filtered] == ["old-primary"]
    assert any("older than 90 days" in log for log in logs)


def test_primary_exemption_matches_handles_case_insensitively_and_ignores_at() -> None:
    settings = _settings().model_copy(
        update={"max_source_age_days": 90, "primary_source_ignores_max_age": True}
    )
    old_primary = _aged_source(url_id="old-primary", account="@example_creator_b", age_days=200)

    filtered, _logs = filter_source_quality(
        [old_primary],
        settings=settings,
        primary_accounts=["example_creator_b"],
    )

    assert [video.source_id for video in filtered] == ["old-primary"]


def test_primary_exemption_stays_off_until_the_setting_is_enabled() -> None:
    """Default-off: naming an account primary must not by itself lift the ceiling."""

    settings = _settings().model_copy(update={"max_source_age_days": 90})
    old_primary = _aged_source(url_id="old-primary", account="example_creator_b", age_days=200)

    filtered, _logs = filter_source_quality(
        [old_primary],
        settings=settings,
        primary_accounts=["example_creator_b"],
    )

    assert filtered == []


def test_stale_source_paths_bypass_the_minimum_age_hold() -> None:
    """B4: same-moment replacement and official alternatives match a current post.

    Those paths deliberately reach for official footage of the moment a branded
    source just published, so applying the schedule's minimum would disable
    clean-source substitution entirely.
    """

    settings = _settings().model_copy(update={"source_min_age_days": 7.0})
    fresh_official = _aged_source(url_id="official", account="tennistv", age_days=0.25)

    filtered, logs = filter_source_quality(
        [fresh_official],
        settings=settings,
        allow_stale_sources=True,
    )

    assert [video.source_id for video in filtered] == ["official"]
    assert not any("Held" in log for log in logs)


def test_official_alternative_keeps_the_ceiling_but_skips_the_minimum_hold() -> None:
    """B4: the two age exemptions are separate knobs.

    The official-alternative path re-applies MAX_SOURCE_AGE_DAYS on purpose, so
    it cannot simply set allow_stale_sources. It must still be able to use a
    brand-new official highlight of the moment a branded source just posted.
    """

    settings = _settings().model_copy(
        update={"source_min_age_days": 7.0, "max_source_age_days": 90}
    )
    fresh_official = _aged_source(url_id="fresh", account="tennistv", age_days=0.25)
    ancient_official = _aged_source(url_id="ancient", account="tennistv", age_days=400)

    filtered, logs = filter_source_quality(
        [fresh_official, ancient_official],
        settings=settings,
        allow_recent_sources=True,
    )

    assert [video.source_id for video in filtered] == ["fresh"]
    assert any("older than 90 days" in log for log in logs)
    assert not any("Held" in log for log in logs)


def test_undated_source_is_held_by_the_age_floor() -> None:
    """A missing timestamp must not silently switch the schedule off.

    Accepting an over-old clip is a quality matter, but the floor exists to stop
    the pipeline reposting the instant a source lands, so an unknown date is
    held rather than admitted.
    """

    settings = _settings().model_copy(update={"source_min_age_days": 3.0})
    undated = _source(url_id="undated1", views=900_000).model_copy(
        update={"published_at": None}
    )

    filtered, logs = filter_source_quality([undated], settings=settings)

    assert filtered == []
    assert any("younger than 3 days" in log for log in logs)


def test_undated_source_is_still_accepted_without_a_floor() -> None:
    settings = _settings()
    undated = _source(url_id="undated2", views=900_000).model_copy(
        update={"published_at": None}
    )

    filtered, _logs = filter_source_quality([undated], settings=settings)

    assert len(filtered) == 1


def test_account_normalisation_survives_leading_whitespace_and_at_sign() -> None:
    """The strip must precede the '@' removal or the prefix is never dropped."""

    assert normalize_account_name(" @example_creator_b") == "example_creator_b"
    assert normalize_account_name("@example_creator_a") == "example_creator_a"
    assert normalize_account_name("  EXAMPLE_CREATOR_C  ") == "example_creator_c"


def test_preferred_account_breaks_a_tie_between_equal_candidates() -> None:
    """The digest measures retention per origin account, so it lands here.

    The scout pools every account's results before ranking, so the order of the
    account list decides nothing at all. This term is the only thing that can
    act on a per-account finding.
    """

    settings = _settings(preferred_source_accounts=frozenset({"example_creator_c"}))
    # Identical in every other term, including the text the viral score reads,
    # so only the account can separate them. The preferred one is second, and a
    # stable sort would leave it second if the term did nothing.
    ordinary = _source(url_id="tied", views=528_892, likes=9_271, account="example_creator_a")
    preferred = _source(url_id="tied", views=528_892, likes=9_271, account="example_creator_c")

    ranked = sorted(
        [ordinary, preferred],
        key=lambda video: source_quality_sort_key(video, settings=settings),
        reverse=True,
    )

    assert ranked[0].origin_account == "example_creator_c"


def test_preferred_account_never_promotes_a_worse_clip() -> None:
    """A favoured account is a tiebreak, not an override.

    Ranked below every per-video signal, so a candidate that loses on a real
    quality difference keeps losing however well its account retains.
    """

    settings = _settings(preferred_source_accounts=frozenset({"example_creator_c"}))
    preferred_but_unrenderable = _source(
        url_id="preferred-unknown-duration",
        views=900_000,
        duration=None,
        account="example_creator_c",
    )
    ordinary_but_sound = _source(
        url_id="ordinary-benchmark",
        views=528_892,
        likes=9_271,
        duration=36,
        account="example_creator_a",
    )

    ranked = sorted(
        [preferred_but_unrenderable, ordinary_but_sound],
        key=lambda video: source_quality_sort_key(video, settings=settings),
        reverse=True,
    )

    assert ranked[0].audio_id == "ordinary-benchmark"


def test_preferred_account_matching_ignores_case_and_at_sign() -> None:
    """Same normalisation every other account comparison in the codebase uses."""

    settings = _settings(preferred_source_accounts=frozenset({"@EXAMPLE_CREATOR_C"}))

    assert is_preferred_source_account(
        _source(url_id="a", views=100, account="example_creator_c"),
        settings=settings,
    )


def test_no_preferred_accounts_leaves_ranking_untouched() -> None:
    """The default is empty, and an empty set must not reorder anything."""

    settings = _settings()
    first = _source(url_id="tied", views=528_892, likes=9_271, account="example_creator_a")
    second = _source(url_id="tied", views=528_892, likes=9_271, account="example_creator_c")

    assert source_quality_sort_key(first, settings=settings) == source_quality_sort_key(
        second, settings=settings
    )
