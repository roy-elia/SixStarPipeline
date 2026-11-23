"""Strategist behavior tests for mock-mode safety."""

from __future__ import annotations

import pytest

import agents.strategist as strategist
import agents.strategist as strategist_module
from config import Settings
from models import (
    CreativeBrief,
    PipelineState,
    Platform,
    SourceMediaAnalysis,
    SourceVideoAsset,
    SourceVisualAssessment,
    VideoEditClip,
    VideoEditRole,
)
from services.reviewer_feedback import FeedbackCategory
from services.creative_experiments import CreativeExperimentStore, ExperimentRegistration
from services.source_quality import canonical_source_key


@pytest.mark.asyncio
async def test_mock_strategist_does_not_generate_filler_overlays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account="example_creator_j",
        video_url="https://www.youtube.com/shorts/FakeYtId001",
        duration_seconds=36,
        view_count=528_892,
        like_count=9_271,
        comment_count=98,
        save_count=0,
        audio_id="FakeYtId001",
        raw_transcript="Average Djokovic vs Alcaraz Rally.",
    )
    state = PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        target_accounts=["example_creator_j"],
        scouted_videos=[source],
    )
    monkeypatch.setattr(
        strategist,
        "get_settings",
        lambda: Settings(mock_mode=True, _env_file=None),
    )

    update = await strategist.run_strategist(state)

    brief = CreativeBrief.model_validate(update["active_brief"])
    assert brief.hook_text == "Average Djokovic vs Alcaraz Rally"
    assert all(clip.overlay_text is None for clip in brief.clips)


def test_analysis_experiment_assignment_is_stable_and_youtube_only(tmp_path) -> None:
    source = SourceVideoAsset(
        platform=Platform.TIKTOK,
        origin_account="example_creator_b",
        video_url="https://example.com/stable-assignment",
        duration_seconds=36,
        view_count=100_000,
        comment_count=100,
        save_count=10,
        audio_id="stable",
        raw_transcript="Alcaraz and Sinner rally",
    )
    settings = Settings(
        mock_mode=True,
        creative_experiment_enabled=True,
        creative_analysis_variant_share=0.999,
        youtube_performance_enabled=True,
        creative_experiment_ledger_path=tmp_path / "experiments.sqlite",
        _env_file=None,
    )
    store = CreativeExperimentStore(settings)
    store.preregister(
        ExperimentRegistration(
            experiment_id=settings.creative_experiment_id,
            hypothesis="Grounded analysis improves subscriber conversion.",
            primary_metric="subscriber_conversion",
            minimum_posts_per_variant=2,
            guardrail_metric="retention",
            guardrail_threshold=0.75,
            stop_rule="Stop after the sample floor or a retention breach.",
        )
    )
    store.approve(settings.creative_experiment_id, approved_by="operator")

    first = strategist._creative_format_assignment(
        source,
        destination_platform=Platform.YOUTUBE_SHORTS,
        settings=settings,
    )
    second = strategist._creative_format_assignment(
        source,
        destination_platform=Platform.YOUTUBE_SHORTS,
        settings=settings,
    )

    assert first == second == ("analysis", "analysis-edit-v1")
    assert strategist._creative_format_assignment(
        source,
        destination_platform=Platform.TIKTOK,
        settings=settings,
    ) == ("highlight", None)


def test_youtube_analysis_is_the_non_experiment_default_when_required() -> None:
    source = SourceVideoAsset(
        platform=Platform.TIKTOK,
        origin_account="creator",
        video_url="https://example.com/source",
        view_count=100,
        comment_count=2,
        save_count=1,
        audio_id="audio",
        raw_transcript="A complete tennis rally.",
    )
    settings = Settings(
        mock_mode=True,
        youtube_transformative_analysis_required=True,
        creative_experiment_enabled=False,
        _env_file=None,
    )

    assert strategist._creative_format_assignment(
        source,
        destination_platform=Platform.YOUTUBE_SHORTS,
        settings=settings,
    ) == ("analysis", None)


def test_analysis_copy_falls_back_when_the_model_invents_a_result() -> None:
    source = SourceVideoAsset(
        platform=Platform.TIKTOK,
        origin_account="example_creator_b",
        video_url="https://example.com/grounding",
        duration_seconds=36,
        view_count=100_000,
        comment_count=100,
        save_count=10,
        audio_id="grounding",
        raw_transcript="Alcaraz and Sinner exchange shots in a rally",
    )

    text = strategist._grounded_analysis_text(
        "Djokovic wins this unbelievable match point",
        source,
    )

    assert text == "Watch how the rally shapes the point"


def test_creative_brief_enforces_analysis_variant_contract() -> None:
    source = SourceVideoAsset(
        platform=Platform.TIKTOK,
        origin_account="example_creator_b",
        video_url="https://example.com/brief-contract",
        duration_seconds=36,
        view_count=100_000,
        comment_count=100,
        save_count=10,
        audio_id="brief-contract",
        raw_transcript="Alcaraz rally",
    )

    with pytest.raises(ValueError, match="requires analysis_text"):
        CreativeBrief(
            source=source,
            hook_text="Alcaraz rally point",
            format_variant="analysis",
            experiment_id="analysis-edit-v1",
            clips=[VideoEditClip(start_time=0, end_time=30)],
        )


def test_clip_planner_normalizes_subframe_source_shortfall() -> None:
    source = SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account="example_creator_b",
        video_url="https://www.youtube.com/shorts/rounded",
        duration_seconds=29.91,
        view_count=100_000,
        comment_count=10,
        save_count=1,
        audio_id="rounded",
        raw_transcript="Alcaraz and Sinner rally",
    )

    clips = strategist._planned_clips(source, feedback_counts={})

    assert clips[0].start_time == 0
    assert clips[0].end_time == 30
    assert clips[0].duration_seconds == 30


def test_creative_brief_rejects_clip_outside_analyzed_window() -> None:
    source = SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account="example_creator_b",
        video_url="https://www.youtube.com/watch?v=approved-window",
        duration_seconds=54,
        view_count=500_000,
        comment_count=100,
        save_count=20,
        audio_id="approved-window",
        raw_transcript="Alcaraz and Sinner exchange shots in a live rally",
        media_analysis=SourceMediaAnalysis(
            duration_seconds=54,
            width=1920,
            height=1080,
            fps=30,
            has_audio=True,
            mean_motion_score=12,
            peak_motion_score=30,
            recommended_start_time=0,
            recommended_end_time=36,
            technical_quality_score=90,
        ),
    )

    with pytest.raises(ValueError, match="approved media-analysis window"):
        CreativeBrief(
            source=source,
            hook_text="Alcaraz redirects the rally",
            clips=[VideoEditClip(start_time=0, end_time=45)],
        )


def test_editorial_feedback_shapes_the_window_without_a_replay() -> None:
    source = SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account="example_creator_b",
        video_url="https://www.youtube.com/watch?v=editorial",
        duration_seconds=54,
        view_count=500_000,
        comment_count=100,
        save_count=20,
        audio_id="editorial",
        raw_transcript="Alcaraz and Sinner exchange shots in a live rally",
        media_analysis=SourceMediaAnalysis(
            duration_seconds=54,
            width=1920,
            height=1080,
            fps=30,
            has_audio=True,
            mean_motion_score=12,
            peak_motion_score=30,
            recommended_start_time=0,
            recommended_end_time=36,
            technical_quality_score=90,
        ),
    )

    clips = strategist._planned_clips(
        source,
        feedback_counts={FeedbackCategory.NEEDS_MEANINGFUL_EDIT: 1},
    )

    # This used to append a replay of (34, 36) onto a primary that already ran
    # to 36, so the last two seconds played twice and the edit ended on the
    # slowed repeat. Editorial feedback still shapes the window; it no longer
    # buys a second pass over footage the viewer just watched.
    assert [clip.role for clip in clips] == [VideoEditRole.PRIMARY]
    assert [(clip.start_time, clip.end_time) for clip in clips] == [(0, 36)]
    assert sum(clip.duration_seconds for clip in clips) == 36
    assert clips[0].playback_rate == 1.0


def _short_window_source(
    *,
    source_duration: float,
    approved_start: float,
    approved_end: float,
) -> SourceVideoAsset:
    return SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account="example_creator_b",
        video_url="https://www.youtube.com/watch?v=shortwindow",
        duration_seconds=source_duration,
        view_count=500_000,
        comment_count=100,
        save_count=20,
        audio_id="shortwindow",
        raw_transcript="Alcaraz and Sinner exchange shots in a live rally",
        media_analysis=SourceMediaAnalysis(
            duration_seconds=source_duration,
            width=1920,
            height=1080,
            fps=30,
            has_audio=True,
            mean_motion_score=12,
            peak_motion_score=30,
            recommended_start_time=approved_start,
            recommended_end_time=approved_end,
            technical_quality_score=90,
        ),
    )


def test_a_short_approved_window_is_widened_earlier_not_later() -> None:
    """The real 2026-08-17 failure: a 27.05s approved window crashed the graph.

    Widening at the end would pull in the creator's outro card, which is the
    footage the payoff replay was removed for showing twice.
    """

    source = _short_window_source(
        source_duration=60.0, approved_start=5.0, approved_end=32.05
    )

    clips = strategist._planned_clips(source, feedback_counts={})

    assert sum(clip.duration_seconds for clip in clips) >= 30.0
    assert clips[0].end_time == 32.05
    assert clips[0].start_time == 2.05


def test_a_window_already_at_the_source_start_is_widened_at_the_end() -> None:
    """The other real one: 0.0-24.61, with no earlier footage to borrow."""

    source = _short_window_source(
        source_duration=60.0, approved_start=0.0, approved_end=24.613
    )

    clips = strategist._planned_clips(source, feedback_counts={})

    assert sum(clip.duration_seconds for clip in clips) >= 30.0
    assert clips[0].start_time == 0.0


def test_a_source_too_short_to_reach_the_floor_never_builds_a_brief() -> None:
    """A source that cannot make 30s must be refused, not raised over.

    Reaching CreativeBrief with a 25s clip is what paged the operator every
    seven minutes; an unusable source is a candidate to reject.
    """

    source = _short_window_source(
        source_duration=25.0, approved_start=0.0, approved_end=25.0
    )

    assert strategist._planned_clips(source, feedback_counts={}) == []


def test_short_edit_rescue_builds_one_native_25_second_clip() -> None:
    source = _short_window_source(
        source_duration=25.0, approved_start=0.0, approved_end=25.0
    )
    settings = Settings(
        mock_mode=True,
        source_short_edit_rescue_enabled=True,
        min_source_duration_seconds=20,
        _env_file=None,
    )

    clips = strategist._planned_clips(
        source,
        feedback_counts={},
        settings=settings,
    )

    assert len(clips) == 1
    assert clips[0].start_time == 0.0
    assert clips[0].end_time == 25.0


def test_aep_style_feedback_does_not_reactivate_the_replay() -> None:
    source = SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account="sinneraep",
        video_url="https://www.youtube.com/watch?v=aep-style",
        duration_seconds=36,
        view_count=500_000,
        comment_count=100,
        save_count=20,
        audio_id="aep-style",
        raw_transcript="Sinner and Alcaraz complete a long rally",
    )

    clips = strategist._planned_clips(
        source,
        feedback_counts={FeedbackCategory.AEP_STYLE_MISMATCH: 1},
    )

    assert [clip.role for clip in clips] == [VideoEditRole.PRIMARY]
    assert clips[0].playback_rate == 1.0


def test_grounded_hook_replaces_hype_and_unsupported_outcome() -> None:
    source = SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account="account",
        video_url="https://www.youtube.com/watch?v=grounded",
        duration_seconds=36,
        view_count=500_000,
        comment_count=100,
        save_count=20,
        audio_id="grounded",
        raw_transcript="Alcaraz and Sinner play a competitive point",
    )

    assert (
        strategist._grounded_hook_text("Alcaraz hits epic winner", source)
        == "Alcaraz vs Sinner point"
    )


def test_grounded_hook_uses_exact_visible_names_and_rejects_fake_score() -> None:
    source = SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account="example_creator_d",
        video_url="https://www.youtube.com/watch?v=visible-context",
        duration_seconds=39,
        view_count=3_000_000,
        comment_count=100,
        save_count=0,
        audio_id="The Funniest Duo in Tennis",
        raw_transcript="The Funniest Duo in Tennis",
        media_analysis=SourceMediaAnalysis(
            duration_seconds=39,
            width=1080,
            height=1440,
            fps=60,
            has_audio=True,
            mean_motion_score=10,
            peak_motion_score=50,
            recommended_start_time=0,
            recommended_end_time=36,
            technical_quality_score=95,
            visual_assessment=SourceVisualAssessment(
                content_type="live_match",
                tennis_court_visible=True,
                active_point_visible=True,
                multiple_players_visible=True,
                shot_exchange_visible=True,
                point_payoff_visible=True,
                scoreboard_or_match_context_visible=True,
                large_obstructive_text=False,
                ranking_or_list_format=False,
                persistent_decorative_text=False,
                foreign_watermark_visible=False,
                video_quality_score=8,
                action_score=8,
                vertical_fit_score=9,
                viral_moment_score=9,
                summary="Kyrgios and Djokovic complete a rally.",
            ),
            visible_player_names=["Kyrgios", "Djokovic"],
            visible_event_text="Brisbane",
        ),
    )

    assert strategist._grounded_hook_text("Brisbane leads by one!", source) == (
        "Djokovic vs Kyrgios rally"
    )
    assert strategist._grounded_hook_text("De Minaur and Kyrgios", source) == (
        "Djokovic vs Kyrgios rally"
    )
    assert strategist._grounded_hook_text("Djokovic wins the game", source) == (
        "Djokovic vs Kyrgios rally"
    )
    assert strategist._grounded_hook_text("Djokovic battle for net", source) == (
        "Djokovic vs Kyrgios rally"
    )


def test_grounded_hook_rejects_vague_or_overlong_wording() -> None:
    source = SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account="account",
        video_url="https://www.youtube.com/watch?v=grounded-action",
        duration_seconds=36,
        view_count=10_000,
        comment_count=50,
        save_count=0,
        audio_id="grounded-action",
        raw_transcript="Alcaraz and Sinner trade forehands in a long rally",
    )

    assert strategist._grounded_hook_text("Look at this", source) == (
        "Alcaraz vs Sinner rally"
    )
    assert strategist._grounded_hook_text(
        "Alcaraz shows a very long and dramatic rally here",
        source,
    ) == "Alcaraz vs Sinner rally"


def _asset(source_id: str, views: int) -> SourceVideoAsset:
    return SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account="example_creator_i",
        video_url=f"https://cdn.example.com/{source_id}.mp4",
        source_id=source_id,
        view_count=views,
        comment_count=1,
        save_count=1,
        audio_id="sound-1",
        raw_transcript="Alcaraz rips a return winner.",
    )


def test_an_excluded_source_is_never_selected_again() -> None:
    """A clip the reviewer called boring must not be ranked straight back."""

    best = _asset("best", 1_000_000)
    runner_up = _asset("runner-up", 10)

    chosen = strategist_module._best_source_video(
        [best, runner_up],
        excluded_source_keys=(canonical_source_key(best),),
    )

    assert chosen.source_id == "runner-up"


def test_exhausting_the_pool_is_an_error_rather_than_a_silent_repeat() -> None:
    """Better to end the run than to hand back the clip that was refused."""

    only = _asset("only", 10)

    with pytest.raises(ValueError):
        strategist_module._best_source_video(
            [only], excluded_source_keys=(canonical_source_key(only),)
        )


def _revising_state(reason: FeedbackCategory, brief) -> PipelineState:
    return PipelineState(
        destination_platform=Platform.TIKTOK,
        target_accounts=[],
        scouted_videos=[_asset("other", 1_000_000), brief.source],
        active_brief=brief,
        revision_reason=reason.value,
        revision_round=1,
    )


def test_a_weak_moment_re_cut_keeps_the_clip_even_if_ranking_moved() -> None:
    """The rejection itself shifts the ranking, so re-ranking would drift."""

    from models import CreativeBrief, VideoEditClip

    pinned = _asset("pinned", 1)
    brief = CreativeBrief(
        source=pinned,
        hook_text="Alcaraz return winner",
        clips=[VideoEditClip(start_time=0, end_time=30)],
        fact_checks=[],
    )

    chosen = strategist_module._revision_source(
        _revising_state(FeedbackCategory.WEAK_MOMENT, brief)
    )

    assert chosen is not None and chosen.source_id == "pinned"


def test_a_wrong_clip_does_not_pin_anything() -> None:
    """Here a different video is the whole point of the round."""

    from models import CreativeBrief, VideoEditClip

    brief = CreativeBrief(
        source=_asset("rejected", 1),
        hook_text="Alcaraz return winner",
        clips=[VideoEditClip(start_time=0, end_time=30)],
        fact_checks=[],
    )

    assert (
        strategist_module._revision_source(
            _revising_state(FeedbackCategory.BORING_SOURCE, brief)
        )
        is None
    )


def test_a_first_pass_pins_nothing() -> None:
    state = PipelineState(
        destination_platform=Platform.TIKTOK,
        target_accounts=[],
        scouted_videos=[_asset("a", 1)],
    )

    assert strategist_module._revision_source(state) is None


def test_the_mock_strategist_varies_its_hook_by_revision_round() -> None:
    """Otherwise a mock re-cut returns the same brief and the loop looks alive.

    The no-change guard would catch it, but every mock revision would die there
    and the loop would appear broken for a reason that is only ever a fixture.
    """

    video = _asset("same", 10)

    first = strategist_module._mock_hook_text(video, revision_round=0)
    second = strategist_module._mock_hook_text(video, revision_round=1)
    third = strategist_module._mock_hook_text(video, revision_round=2)

    assert len({first, second, third}) == 3


def test_reviewer_words_become_a_direct_instruction() -> None:
    """Their words steer this one re-cut; they are not a learned preference."""

    block = strategist_module._revision_instruction_block(
        FeedbackCategory.WEAK_MOMENT.value, "the rally drags before the winner"
    )

    assert "the rally drags before the winner" in block
    assert block.strip().startswith("The reviewer rejected")


def test_a_revision_without_words_still_names_the_reason() -> None:
    """A pressed button with no prose is still a usable instruction."""

    block = strategist_module._revision_instruction_block(
        FeedbackCategory.WEAK_HOOK.value, None
    )

    assert "weak_hook" in block


def test_a_first_pass_carries_no_revision_instruction() -> None:
    assert strategist_module._revision_instruction_block(None, None) == ""


def _replay_trigger_source() -> SourceVideoAsset:
    return SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account="sinneraep",
        video_url="https://www.youtube.com/watch?v=no-replay",
        duration_seconds=36,
        view_count=500_000,
        comment_count=100,
        save_count=20,
        audio_id="no-replay",
        raw_transcript="Sinner and Alcaraz complete a long rally",
    )


@pytest.mark.parametrize(
    "feedback_counts",
    [
        {},
        {FeedbackCategory.NEEDS_MEANINGFUL_EDIT: 1},
        {FeedbackCategory.AEP_STYLE_MISMATCH: 1},
        {FeedbackCategory.NEEDS_MEANINGFUL_EDIT: 3, FeedbackCategory.AEP_STYLE_MISMATCH: 2},
    ],
)
def test_no_plan_shows_the_same_footage_twice(feedback_counts) -> None:
    """No clip may cover source another clip in the same plan already covered.

    The payoff replay used to append the primary's own last two seconds back
    onto the end of it, so every render played that footage twice and then
    finished on the slowed repeat rather than on the point. Recovered plans
    showed it in 64 of 65 runs. Whatever the feedback history says, a plan that
    replays itself is not one we ship.
    """

    clips = strategist._planned_clips(
        _replay_trigger_source(), feedback_counts=feedback_counts
    )

    spans = [(clip.start_time, clip.end_time) for clip in clips]
    for index, (start, end) in enumerate(spans):
        for other_start, other_end in spans[index + 1 :]:
            overlap = min(end, other_end) - max(start, other_start)
            assert overlap <= 0, (
                f"{feedback_counts}: ({start}, {end}) and "
                f"({other_start}, {other_end}) overlap by {overlap}s"
            )


@pytest.mark.parametrize(
    "feedback_counts",
    [
        {FeedbackCategory.NEEDS_MEANINGFUL_EDIT: 1},
        {FeedbackCategory.AEP_STYLE_MISMATCH: 1},
    ],
)
def test_editorial_feedback_no_longer_appends_a_replay(feedback_counts) -> None:
    """Feedback steers the edit, but it can no longer switch the replay back on."""

    clips = strategist._planned_clips(
        _replay_trigger_source(), feedback_counts=feedback_counts
    )

    assert [clip.role for clip in clips] == [VideoEditRole.PRIMARY]
    assert all(clip.playback_rate == 1.0 for clip in clips)
