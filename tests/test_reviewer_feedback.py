"""Typed learning and private-storage tests for Telegram reviewer feedback."""

from __future__ import annotations

import json
import stat
from collections import Counter

import pytest

import agents.strategist as strategist
from config import Settings
from models import (
    Platform,
    SourceMediaAnalysis,
    SourceVideoAsset,
    SourceVisualAssessment,
)
from services.reviewer_feedback import (
    FeedbackCategory,
    FeedbackStore,
    ReviewerFeedback,
    TelegramReviewOutcome,
    classify_feedback,
    extract_feedback_watermark_intervals,
    feedback_requires_clean_source_substitution,
    feedback_requests_editorial_edit,
    feedback_requires_watermark_scan,
    feedback_source_priority,
    learned_preference_instructions,
    load_creative_preference_profile,
    load_feedback_watermarked_accounts,
    load_feedback_watermarked_source_keys,
    load_feedback_watermark_intervals,
    sanitize_feedback_text,
)


def _review(**overrides: object) -> ReviewerFeedback:
    values: dict[str, object] = {
        "thread_id": "thread-1",
        "render_id": "render-1",
        "content_sha256": "a" * 64,
        "approved": False,
        "feedback_text": "The video is squished and the text covers the shots.",
        "categories": [
            FeedbackCategory.SQUISHED_VIDEO,
            FeedbackCategory.TEXT_OBSTRUCTS_ACTION,
        ],
        "source_platform": Platform.YOUTUBE_SHORTS,
        "destination_platform": Platform.TIKTOK,
        "origin_account": "example_creator_b",
        "source_id": "source-1",
    }
    values.update(overrides)
    return ReviewerFeedback(**values)


def _analysis_for_feedback(
    *,
    shot_exchange_visible: bool,
    point_payoff_visible: bool,
    viral_moment_score: int,
) -> SourceMediaAnalysis:
    return SourceMediaAnalysis(
        duration_seconds=36,
        width=1920,
        height=1080,
        fps=30,
        has_audio=True,
        mean_motion_score=12,
        peak_motion_score=30,
        recommended_start_time=0,
        recommended_end_time=36,
        technical_quality_score=90,
        visual_assessment=SourceVisualAssessment(
            content_type="live_match",
            tennis_court_visible=True,
            active_point_visible=True,
            multiple_players_visible=True,
            shot_exchange_visible=shot_exchange_visible,
            point_payoff_visible=point_payoff_visible,
            scoreboard_or_match_context_visible=True,
            large_obstructive_text=False,
            ranking_or_list_format=False,
            persistent_decorative_text=False,
            foreign_watermark_visible=False,
            video_quality_score=8,
            action_score=8,
            vertical_fit_score=8,
            viral_moment_score=viral_moment_score,
            summary="A complete competitive tennis point.",
        ),
    )


def test_classifier_maps_known_quality_problems() -> None:
    categories = classify_feedback(
        "Nothing interesting happens, there is no rally. It looks cropped and "
        "squished, text covers the shots, the colours are tacky, and titles stay "
        "on screen too long. It won't go viral."
    )

    assert set(categories) == {
        FeedbackCategory.BORING_SOURCE,
        FeedbackCategory.NO_TENNIS_ACTION,
        FeedbackCategory.WEAK_MOMENT,
        FeedbackCategory.BAD_CROP,
        FeedbackCategory.SQUISHED_VIDEO,
        FeedbackCategory.TEXT_OBSTRUCTS_ACTION,
        FeedbackCategory.TEXT_STYLE,
        FeedbackCategory.TEXT_TOO_LONG,
    }


def test_unknown_feedback_is_kept_as_other() -> None:
    assert classify_feedback("Please try a completely different creative direction") == [
        FeedbackCategory.OTHER
    ]


def test_classifier_remains_polarity_blind_for_resolved_watermark_wording() -> None:
    assert classify_feedback("The watermark is gone now") == [
        FeedbackCategory.SOURCE_WATERMARK
    ]


def test_make_it_longer_maps_to_too_short() -> None:
    assert classify_feedback("We need to make it longer") == [
        FeedbackCategory.TOO_SHORT
    ]


def test_raw_clip_needing_edits_maps_to_meaningful_edit() -> None:
    assert classify_feedback(
        "This is a good raw clip but it needs edits otherwise it will get copyright striked"
    ) == [FeedbackCategory.NEEDS_MEANINGFUL_EDIT]


def test_reference_channel_feedback_maps_to_aep_style_mismatch() -> None:
    categories = classify_feedback(
        "The edit should be like those of Sinner AEP or Alcaraz AEP on YouTube"
    )

    assert categories == [FeedbackCategory.AEP_STYLE_MISMATCH]


def test_personal_edit_style_and_quality_rejection_is_actionable() -> None:
    categories = classify_feedback(
        "This is not the kind of edit I post its not good quality"
    )

    assert categories == [
        FeedbackCategory.WEAK_MOMENT,
        FeedbackCategory.AEP_STYLE_MISMATCH,
    ]


def test_transient_creator_mark_maps_to_source_watermark() -> None:
    categories = classify_feedback(
        "At 20 to 25 seconds a watermark pops up and we want clean footage"
    )

    assert categories == [FeedbackCategory.SOURCE_WATERMARK]


def test_watermark_intervals_are_extracted_and_bounded() -> None:
    assert extract_feedback_watermark_intervals(
        "The mark appears from 16 to 21 seconds and again at 40-44 seconds."
    ) == ((16.0, 21.0), (40.0, 44.0))
    assert extract_feedback_watermark_intervals(
        "Ignore malformed windows 21-16 and 10-99 seconds."
    ) == ()


def test_watermark_typo_still_maps_to_source_watermark() -> None:
    categories = classify_feedback(
        "There is a watermakr by Sinner AEP and it needs a clean replacement."
    )

    assert FeedbackCategory.SOURCE_WATERMARK in categories
    assert FeedbackCategory.AEP_STYLE_MISMATCH in categories


def test_watermark_feedback_enables_focused_source_scan(tmp_path) -> None:
    settings = Settings(
        mock_mode=True,
        reviewer_feedback_path=tmp_path / "reviewer_feedback.sqlite",
        _env_file=None,
    )
    store = FeedbackStore.from_settings(settings)
    store.record(
        _review(
            approved=True,
            feedback_text="A creator watermark appears briefly.",
            categories=[],
        )
    )

    assert feedback_requires_watermark_scan(settings)
    assert feedback_requires_clean_source_substitution(settings)


def test_watermark_feedback_persists_exact_source_rejection_key(tmp_path) -> None:
    settings = Settings(
        mock_mode=True,
        reviewer_feedback_path=tmp_path / "reviewer_feedback.sqlite",
        _env_file=None,
    )
    FeedbackStore.from_settings(settings).record(
        _review(
            feedback_text="A creator watermark appears from 16 to 21 seconds.",
            categories=[FeedbackCategory.SOURCE_WATERMARK],
            source_id="video-watermarked",
        )
    )
    FeedbackStore.from_settings(settings).record(
        _review(
            thread_id="thread-clean",
            render_id="render-clean",
            approved=True,
            feedback_text="Perfect rally.",
            categories=[FeedbackCategory.OTHER],
            source_id="video-clean",
        )
    )

    assert load_feedback_watermarked_source_keys(settings) == frozenset(
        {(Platform.YOUTUBE_SHORTS.value, "video-watermarked")}
    )
    assert load_feedback_watermarked_accounts(settings) == frozenset()
    source = SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account="example_creator_b",
        video_url="https://youtube.com/shorts/video-watermarked",
        source_id="video-watermarked",
        view_count=1,
        comment_count=0,
        save_count=0,
        audio_id="source-audio",
        raw_transcript="Tennis point",
    )
    assert load_feedback_watermark_intervals(source, settings) == ((16.0, 21.0),)

    FeedbackStore.from_settings(settings).record(
        _review(
            thread_id="thread-watermarked-2",
            render_id="render-watermarked-2",
            feedback_text="The same account watermark appears again.",
            categories=[FeedbackCategory.SOURCE_WATERMARK],
            source_id="video-watermarked-2",
        )
    )

    assert load_feedback_watermarked_accounts(settings) == frozenset(
        {"example_creator_b"}
    )


def test_feedback_redacts_secrets_and_url_queries() -> None:
    sanitized = sanitize_feedback_text(
        "token: 1234567890:ABCDEFGHIJKLMNOPQRSTUVWXYZ_abcd12345678 "
        "https://example.com/watch?v=secret#fragment password=hunter2"
    )

    assert "ABCDEFGHIJKLMNOPQRSTUVWXYZ" not in sanitized
    assert "v=secret" not in sanitized
    assert "fragment" not in sanitized
    assert "hunter2" not in sanitized
    assert "https://example.com/watch" in sanitized


def test_reject_may_omit_feedback() -> None:
    outcome = TelegramReviewOutcome(approved=False)

    assert outcome.feedback_text is None
    assert outcome.categories == []


def test_feedback_store_is_private_and_does_not_chmod_shared_parent(tmp_path) -> None:
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o755)
    requested = shared / "reviewer_feedback.sqlite"
    store = FeedbackStore(requested, max_examples=10)

    record_id = store.record(_review())

    assert record_id > 0
    assert stat.S_IMODE(shared.stat().st_mode) == 0o755
    assert stat.S_IMODE(store.path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    assert store.category_counts() == Counter(
        {
            FeedbackCategory.SQUISHED_VIDEO: 1,
            FeedbackCategory.TEXT_OBSTRUCTS_ACTION: 1,
        }
    )


def test_feedback_store_upserts_one_render_and_sanitizes_text(tmp_path) -> None:
    store = FeedbackStore(tmp_path / "reviewer_feedback.sqlite", max_examples=10)
    store.record(_review())
    store.record(
        _review(
            approved=True,
            feedback_text="Better, but bad title api_key=super-secret",
            categories=[FeedbackCategory.BAD_METADATA],
        )
    )

    with store._connection() as connection:
        rows = connection.execute(
            "SELECT approved, feedback_text, categories_json FROM reviewer_feedback"
        ).fetchall()

    assert len(rows) == 1
    assert rows[0]["approved"] == 1
    assert "super-secret" not in rows[0]["feedback_text"]
    assert json.loads(rows[0]["categories_json"]) == ["bad_metadata"]


def test_the_store_keeps_categories_the_caller_already_settled(tmp_path) -> None:
    """Classifying the note again must not overrule a category the caller set.

    The store re-derived categories from the text and threw the caller's away,
    which is a second copy of the reconciliation the approval worker had just
    done. When a reviewer pressed Reject, picked a reason and also typed a note
    about something else, the picked reason reached the revision and then died
    here - the row kept only what the classifier read in the prose.
    """

    store = FeedbackStore(tmp_path / "reviewer_feedback.sqlite", max_examples=10)
    store.record(
        _review(
            approved=False,
            feedback_text="The crop is squished and the hook is weak.",
            categories=[FeedbackCategory.SOURCE_WATERMARK],
        )
    )

    with store._connection() as connection:
        stored = json.loads(
            connection.execute(
                "SELECT categories_json FROM reviewer_feedback"
            ).fetchone()["categories_json"]
        )

    # The reviewer's own category leads, because they named it outright.
    assert stored[0] == "source_watermark"
    # What the note said is still learned from, just not instead of it.
    assert "bad_crop" in stored


def test_a_picked_reason_outlives_a_reclassification(tmp_path) -> None:
    """The reason is the reviewer speaking, so re-reading prose cannot erase it.

    ``refresh_classifications`` runs on every store construction and rebuilt
    ``categories_json`` from the note alone. A reason picked alongside a note
    therefore survived until the next store was built - about a millisecond in
    production, since recording a review constructs one. It now has its own
    column, and the rebuild re-sources it from there.
    """

    store = FeedbackStore(tmp_path / "reviewer_feedback.sqlite", max_examples=10)
    store.record(
        _review(
            approved=False,
            feedback_text="The crop is squished and the hook is weak.",
            reason=FeedbackCategory.SOURCE_WATERMARK,
            categories=[],
        )
    )

    def stored(active: FeedbackStore) -> list[str]:
        with active._connection() as connection:
            return json.loads(
                connection.execute(
                    "SELECT categories_json FROM reviewer_feedback"
                ).fetchone()["categories_json"]
            )

    assert "source_watermark" in stored(store)
    # Any later construction runs the refresh; the reason must still be there.
    rebuilt = FeedbackStore(tmp_path / "reviewer_feedback.sqlite", max_examples=10)
    categories = stored(rebuilt)
    assert categories[0] == "source_watermark"
    # And the prose is still re-derived, which is what the refresh is for.
    assert "bad_crop" in categories


def test_the_reason_column_is_what_makes_it_durable(tmp_path) -> None:
    """Stored in its own column, not inferred back out of the category list."""

    store = FeedbackStore(tmp_path / "reviewer_feedback.sqlite", max_examples=10)
    store.record(
        _review(approved=False, reason=FeedbackCategory.BORING_SOURCE, categories=[])
    )

    with store._connection() as connection:
        assert (
            connection.execute(
                "SELECT reason FROM reviewer_feedback"
            ).fetchone()["reason"]
            == "boring_source"
        )


def test_a_review_with_no_reason_stores_null(tmp_path) -> None:
    """Most reviews have no picked reason and must not invent one."""

    store = FeedbackStore(tmp_path / "reviewer_feedback.sqlite", max_examples=10)
    store.record(_review(approved=True, feedback_text=None, categories=[]))

    with store._connection() as connection:
        assert (
            connection.execute(
                "SELECT reason FROM reviewer_feedback"
            ).fetchone()["reason"]
            is None
        )


def test_a_late_reply_does_not_erase_the_picked_reason(tmp_path) -> None:
    """The feedback worker upserts follow-up notes with no reason of its own.

    Reject with a picked reason, then a later reply about something else: the
    reason-less second write must keep the reason the reviewer already named,
    both in its column and at the front of the derived view.
    """

    store = FeedbackStore(tmp_path / "reviewer_feedback.sqlite", max_examples=10)
    store.record(
        _review(
            approved=False,
            feedback_text=None,
            categories=[],
            reason=FeedbackCategory.SOURCE_WATERMARK,
        )
    )
    store.record(
        _review(approved=False, feedback_text="The hook is weak.", categories=[])
    )

    with store._connection() as connection:
        row = connection.execute(
            "SELECT reason, categories_json FROM reviewer_feedback"
        ).fetchone()
    assert row["reason"] == "source_watermark"
    assert json.loads(row["categories_json"])[0] == "source_watermark"


def test_an_unrecognised_stored_reason_does_not_block_the_store(tmp_path) -> None:
    """Refresh runs inside every construction, so it tolerates a bad value.

    One row holding a reason outside today's enum (an older vocabulary, a hand
    edit) must degrade to "no reason" instead of making every FeedbackStore
    construction - and with it all review recording - raise.
    """

    path = tmp_path / "reviewer_feedback.sqlite"
    store = FeedbackStore(path, max_examples=10)
    store.record(_review(approved=False))
    with store._connection() as connection:
        connection.execute(
            "UPDATE reviewer_feedback SET reason = 'not-a-category'"
        )
        connection.commit()

    rebuilt = FeedbackStore(path, max_examples=10)

    with rebuilt._connection() as connection:
        stored = json.loads(
            connection.execute(
                "SELECT categories_json FROM reviewer_feedback"
            ).fetchone()["categories_json"]
        )
    assert "not-a-category" not in stored


def test_a_version_two_stamp_is_accepted_and_healed(tmp_path) -> None:
    """2 came from a partial deploy; opening accepts it and stamps back 1."""

    path = tmp_path / "reviewer_feedback.sqlite"
    store = FeedbackStore(path, max_examples=10)
    store.record(
        _review(approved=False, reason=FeedbackCategory.SOURCE_WATERMARK)
    )
    with store._connection() as connection:
        connection.execute("PRAGMA user_version = 2")

    rebuilt = FeedbackStore(path, max_examples=10)

    with rebuilt._connection() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
        assert (
            connection.execute(
                "SELECT reason FROM reviewer_feedback"
            ).fetchone()["reason"]
            == "source_watermark"
        )


def test_a_fresh_store_stamps_version_one_with_the_reason_column(
    tmp_path,
) -> None:
    """Additive column, no version bump: v1 readers keep opening the file."""

    store = FeedbackStore(tmp_path / "reviewer_feedback.sqlite", max_examples=10)

    with store._connection() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
        columns = {
            str(row["name"])
            for row in connection.execute(
                "PRAGMA table_info(reviewer_feedback)"
            ).fetchall()
        }
    assert "reason" in columns


def test_feedback_store_reclassifies_existing_other_records(tmp_path) -> None:
    store = FeedbackStore(tmp_path / "reviewer_feedback.sqlite", max_examples=10)
    store.record(
        _review(
            feedback_text="We need to make it longer",
            categories=[FeedbackCategory.OTHER],
        )
    )
    with store._connection() as connection:
        connection.execute(
            "UPDATE reviewer_feedback SET categories_json = ?",
            ('["other"]',),
        )

    assert store.refresh_classifications() == 1
    assert store.category_counts() == {FeedbackCategory.TOO_SHORT: 1}


def test_approved_reviews_create_a_capped_positive_account_signal(tmp_path) -> None:
    store = FeedbackStore(tmp_path / "reviewer_feedback.sqlite", max_examples=10)
    for index in range(8):
        store.record(
            _review(
                thread_id=f"thread-{index}",
                render_id=f"render-{index}",
                approved=True,
                feedback_text=None,
                categories=[],
                origin_account="@example_creator_b",
            )
        )

    assert store.account_scores() == {"example_creator_b": 5}


def test_strategist_uses_approved_account_as_a_small_tiebreaker(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(
        mock_mode=True,
        reviewer_feedback_path=tmp_path / "reviewer_feedback.sqlite",
        reviewer_feedback_max_examples=10,
        _env_file=None,
    )
    FeedbackStore.from_settings(settings).record(
        _review(
            approved=True,
            feedback_text=None,
            categories=[],
            origin_account="preferred",
        )
    )
    monkeypatch.setattr(strategist, "get_settings", lambda: settings)
    common = {
        "platform": Platform.YOUTUBE_SHORTS,
        "view_count": 500_000,
        "comment_count": 100,
        "save_count": 20,
        "audio_id": "point",
        "raw_transcript": "Alcaraz match point rally winner",
        "duration_seconds": 35,
    }
    preferred = SourceVideoAsset(
        origin_account="preferred",
        video_url="https://youtube.com/shorts/preferred",
        **common,
    )
    unreviewed = SourceVideoAsset(
        origin_account="unreviewed",
        video_url="https://youtube.com/shorts/unreviewed",
        **common,
    )

    assert strategist._best_source_video([unreviewed, preferred]) is preferred


def test_too_short_feedback_never_expands_past_analyzed_action_window() -> None:
    source = SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account="example_creator_b",
        video_url="https://youtube.com/shorts/action",
        duration_seconds=60,
        view_count=500_000,
        comment_count=100,
        save_count=20,
        audio_id="point",
        raw_transcript="Alcaraz match point rally winner",
        media_analysis=SourceMediaAnalysis(
            duration_seconds=60,
            width=1920,
            height=1080,
            fps=30,
            has_audio=True,
            mean_motion_score=12,
            peak_motion_score=30,
            recommended_start_time=10,
            recommended_end_time=40,
            technical_quality_score=80,
        ),
    )

    clips = strategist._planned_clips(
        source,
        feedback_counts={FeedbackCategory.TOO_SHORT: 1},
    )

    assert clips[0].duration_seconds == 30
    assert clips[0].start_time == 10
    assert clips[0].end_time == 40


def test_learned_instructions_never_include_raw_feedback(tmp_path) -> None:
    settings = Settings(
        mock_mode=True,
        reviewer_feedback_path=tmp_path / "reviewer_feedback.sqlite",
        reviewer_feedback_max_examples=10,
        _env_file=None,
    )
    store = FeedbackStore.from_settings(settings)
    store.record(
        _review(
            feedback_text="Private prose: text covers the shots",
            categories=[FeedbackCategory.TEXT_OBSTRUCTS_ACTION],
            reason=FeedbackCategory.TEXT_OBSTRUCTS_ACTION,
        )
    )

    instructions = learned_preference_instructions(settings)

    assert any("burned-in text" in instruction for instruction in instructions)
    assert "Private prose" not in " ".join(instructions)


def test_creative_profile_aggregates_decisions_without_raw_prose(tmp_path) -> None:
    settings = Settings(
        mock_mode=True,
        reviewer_feedback_path=tmp_path / "reviewer_feedback.sqlite",
        reviewer_feedback_max_examples=10,
        _env_file=None,
    )
    store = FeedbackStore.from_settings(settings)
    store.record(
        _review(
            feedback_text="Private typography complaint: text covers the shots",
            reason=FeedbackCategory.TEXT_OBSTRUCTS_ACTION,
        )
    )
    store.record(
        _review(
            thread_id="thread-approved",
            render_id="render-approved",
            content_sha256="b" * 64,
            approved=True,
            feedback_text=None,
            categories=[],
        )
    )

    profile = load_creative_preference_profile(settings)

    assert profile.reviewed_count == 2
    assert profile.approved_count == 1
    assert profile.rejected_count == 1
    assert profile.approval_rate == 0.5
    assert profile.typography_mode == "letterbox_only"
    assert "Private typography complaint" not in " ".join(profile.instructions)


def test_creative_profile_is_scoped_to_destination_platform(tmp_path) -> None:
    settings = Settings(
        mock_mode=True,
        reviewer_feedback_path=tmp_path / "reviewer_feedback.sqlite",
        reviewer_feedback_max_examples=10,
        _env_file=None,
    )
    store = FeedbackStore.from_settings(settings)
    store.record(_review())
    store.record(
        _review(
            thread_id="youtube-thread",
            render_id="youtube-render",
            content_sha256="c" * 64,
            destination_platform=Platform.YOUTUBE_SHORTS,
            approved=True,
            feedback_text=None,
            categories=[],
        )
    )

    tiktok = load_creative_preference_profile(
        settings,
        destination_platform=Platform.TIKTOK,
    )
    youtube = load_creative_preference_profile(
        settings,
        destination_platform=Platform.YOUTUBE_SHORTS,
    )

    assert (tiktok.reviewed_count, tiktok.rejected_count) == (1, 1)
    assert (youtube.reviewed_count, youtube.approved_count) == (1, 1)


def test_meaningful_edit_feedback_activates_fixed_instruction(tmp_path) -> None:
    settings = Settings(
        mock_mode=True,
        reviewer_feedback_path=tmp_path / "reviewer_feedback.sqlite",
        reviewer_feedback_max_examples=10,
        _env_file=None,
    )
    FeedbackStore.from_settings(settings).record(
        _review(
            feedback_text="This good raw clip needs edits",
            categories=[FeedbackCategory.NEEDS_MEANINGFUL_EDIT],
            reason=FeedbackCategory.NEEDS_MEANINGFUL_EDIT,
        )
    )

    instructions = learned_preference_instructions(settings)

    assert feedback_requests_editorial_edit(settings) is True
    assert any("payoff replay" in instruction for instruction in instructions)
    assert any("reuse permission" in instruction for instruction in instructions)


def test_aep_feedback_activates_original_story_grammar(tmp_path) -> None:
    settings = Settings(
        mock_mode=True,
        reviewer_feedback_path=tmp_path / "reviewer_feedback.sqlite",
        reviewer_feedback_max_examples=10,
        _env_file=None,
    )
    FeedbackStore.from_settings(settings).record(
        _review(
            feedback_text="The edits should look like Alcaraz AEP",
            categories=[FeedbackCategory.AEP_STYLE_MISMATCH],
            reason=FeedbackCategory.AEP_STYLE_MISMATCH,
        )
    )

    instructions = learned_preference_instructions(settings)

    assert any("complete point" in instruction for instruction in instructions)
    assert any("Do not copy" in instruction for instruction in instructions)


def test_watermark_feedback_requests_clean_substitution_not_erasure(tmp_path) -> None:
    settings = Settings(
        mock_mode=True,
        reviewer_feedback_path=tmp_path / "reviewer_feedback.sqlite",
        reviewer_feedback_max_examples=10,
        _env_file=None,
    )
    FeedbackStore.from_settings(settings).record(
        _review(
            feedback_text="A creator watermark appears briefly.",
            categories=[FeedbackCategory.SOURCE_WATERMARK],
            reason=FeedbackCategory.SOURCE_WATERMARK,
        )
    )

    instructions = learned_preference_instructions(settings)
    combined = " ".join(instructions)

    assert "substitute a clean metadata-matched copy" in combined
    assert "Never remove" in combined


def test_approved_praise_does_not_activate_learned_complaints(tmp_path) -> None:
    settings = Settings(
        mock_mode=True,
        reviewer_feedback_path=tmp_path / "reviewer_feedback.sqlite",
        reviewer_feedback_max_examples=10,
        _env_file=None,
    )
    FeedbackStore.from_settings(settings).record(
        _review(
            approved=True,
            feedback_text="The crop looks good and the watermark is gone now",
            categories=[],
        )
    )

    combined = " ".join(learned_preference_instructions(settings))

    assert "substitute a clean metadata-matched copy" not in combined
    assert "Preserve the source geometry" not in combined


def test_watermark_feedback_allows_configured_rights_gated_repair(tmp_path) -> None:
    settings = Settings(
        mock_mode=True,
        reviewer_feedback_path=tmp_path / "reviewer_feedback.sqlite",
        source_rights_confirmed=True,
        video_inpainting_backend="vsr_local",
        source_watermark_cleanup_accounts={"example_creator_d"},
        vsr_license_reference="reviewed-test-license",
        _env_file=None,
    )
    FeedbackStore.from_settings(settings).record(
        _review(
            feedback_text="A creator watermark appears briefly.",
            categories=[FeedbackCategory.SOURCE_WATERMARK],
            origin_account="example_creator_d",
        )
    )

    assert feedback_requires_clean_source_substitution(settings) is False


def test_action_feedback_prioritizes_actual_tennis_action() -> None:
    weak = SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account="account",
        video_url="https://youtube.com/shorts/weak",
        view_count=2_000_000,
        comment_count=10,
        save_count=10,
        audio_id="weak",
        raw_transcript="Training montage edit",
    )
    action = SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account="account",
        video_url="https://youtube.com/shorts/action",
        view_count=100_000,
        comment_count=10,
        save_count=10,
        audio_id="action",
        raw_transcript="Alcaraz saves match point with a passing shot rally",
    )
    counts = Counter({FeedbackCategory.NO_TENNIS_ACTION: 1})

    assert feedback_source_priority(action, counts) > feedback_source_priority(
        weak,
        counts,
    )


def test_aep_feedback_prioritizes_complete_point_with_payoff() -> None:
    incomplete_analysis = _analysis_for_feedback(
        shot_exchange_visible=True,
        point_payoff_visible=False,
        viral_moment_score=9,
    )
    complete_analysis = _analysis_for_feedback(
        shot_exchange_visible=True,
        point_payoff_visible=True,
        viral_moment_score=8,
    )
    common = {
        "platform": Platform.YOUTUBE_SHORTS,
        "origin_account": "account",
        "view_count": 500_000,
        "comment_count": 10,
        "save_count": 10,
        "audio_id": "point",
        "raw_transcript": "Alcaraz and Sinner rally",
    }
    incomplete = SourceVideoAsset(
        video_url="https://youtube.com/shorts/incomplete",
        media_analysis=incomplete_analysis,
        **common,
    )
    complete = SourceVideoAsset(
        video_url="https://youtube.com/shorts/complete",
        media_analysis=complete_analysis,
        **common,
    )
    counts = Counter({FeedbackCategory.AEP_STYLE_MISMATCH: 1})

    assert feedback_source_priority(complete, counts) > feedback_source_priority(
        incomplete,
        counts,
    )


def test_feedback_database_rejects_symlink(tmp_path) -> None:
    target = tmp_path / "target.sqlite"
    target.write_bytes(b"")
    requested = tmp_path / "reviewer_feedback.sqlite"
    requested.symlink_to(target)

    with pytest.raises(ValueError, match="symlink"):
        FeedbackStore(requested, max_examples=10)
