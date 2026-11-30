"""The performance review is bounded, evidence-cited, and proposes only."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from config import Settings
from models import Platform
from services.performance_review import (
    PerformanceReviewStore,
    ReviewResult,
    build_evidence,
    render_review_lines,
    run_review,
    validate_result,
)
from services.reviewer_feedback import (
    FeedbackCategory,
    FeedbackStore,
    ReviewerFeedback,
)
from services.weekly_digest import build_digest
from services.youtube_performance import (
    YouTubePerformanceSnapshot,
    YouTubePerformanceStore,
)


NOW = datetime(2026, 10, 24, 16, 0, tzinfo=timezone.utc)


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = dict(
        mock_mode=False,
        mock_scraper=True,
        mock_strategist=True,
        mock_renderer=True,
        mock_telegram=True,
        mock_optimizer=True,
        mock_publisher=True,
        performance_review_enabled=True,
        youtube_performance_ledger_path=tmp_path / "performance.sqlite",
        performance_review_ledger_path=tmp_path / "review.sqlite",
        reviewer_feedback_path=tmp_path / "feedback.sqlite",
        _env_file=None,
    )
    values.update(overrides)
    return Settings(**values)


def _snapshot(video_id: str, window: int, *, age_days: int = 3) -> YouTubePerformanceSnapshot:
    published = NOW - timedelta(days=age_days)
    return YouTubePerformanceSnapshot(
        video_id=video_id,
        thread_id=f"thread-{video_id}",
        source_platform=Platform.TIKTOK,
        source_key=f"key-{video_id}",
        origin_account="@Example_Creator_R",
        hook_text="Alcaraz threads the passing shot",
        metadata_title="Alcaraz Dazzles With Passing Shot 🎾",
        duration_seconds=31.5,
        window_hours=window,
        published_at=published,
        fetched_at=published + timedelta(hours=window + 48),
        views=1200 if window == 72 else 400,
        likes=30,
        comments=4,
        average_view_percentage=71.0,
        subscribers_gained=3,
        metrics_source="analytics_window",
    )


def _feedback(thread: str, *, approved: bool, reason: FeedbackCategory | None) -> ReviewerFeedback:
    return ReviewerFeedback(
        thread_id=thread,
        render_id=f"render-{thread}",
        content_sha256="a" * 64,
        approved=approved,
        feedback_text="private note that must never leave the store",
        reason=reason,
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        origin_account="example_creator_k",
        created_at=NOW - timedelta(days=1),
    )


def _seed(settings: Settings) -> tuple[YouTubePerformanceStore, FeedbackStore]:
    performance = YouTubePerformanceStore(settings=settings)
    performance.record(_snapshot("vid_aaaaaa", 24))
    performance.record(_snapshot("vid_aaaaaa", 72))
    feedback = FeedbackStore.from_settings(settings)
    feedback.record(_feedback("t1", approved=False, reason=FeedbackCategory.WEAK_MOMENT))
    feedback.record(_feedback("t2", approved=False, reason=FeedbackCategory.WEAK_MOMENT))
    feedback.record(_feedback("t3", approved=True, reason=None))
    return performance, feedback


def _result(evidence_keys: list[str], *, verdict: str = "unrated", kind: str = "clip_selection") -> dict[str, Any]:
    return {
        "summary": "One post has raw counts only and rejects cluster on weak moments.",
        "videos": [
            {
                "video_id": "vid_aaaaaa",
                "verdict": verdict,
                "causes": [
                    {"code": "review_rejections", "evidence_keys": evidence_keys, "confidence": "low"}
                ],
            }
        ],
        "proposals": [
            {
                "kind": kind,
                "change": "Prefer clips whose point ends inside the clip window.",
                "expected_effect": "Fewer rejects for weak moments.",
                "measure": "Reject share for weak_moment over the next posts.",
                "evidence_keys": evidence_keys,
                "minimum_posts": 8,
            }
        ],
    }


def _caller(parsed: dict[str, Any], calls: list[dict[str, Any]]):
    async def call(**kwargs: Any) -> Any:
        calls.append(kwargs)
        return SimpleNamespace(parsed=parsed, cost_usd=Decimal("0.03"))

    return call


def test_raw_only_evidence_has_counts_but_no_derived_fields_or_notes(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    performance, feedback = _seed(settings)

    evidence = build_evidence(
        settings,
        now=NOW,
        performance_store=performance,
        feedback_store=feedback,
        review_store=PerformanceReviewStore(settings=settings),
    )

    assert evidence.mode == "raw_only"
    assert evidence.facts["video.vid_aaaaaa.views_72h"] == 1200
    assert evidence.facts["rejects.reason.weak_moment"] == 2
    assert evidence.facts["rejects.account.example_creator_k"] == 2
    assert not any("retention" in key or "subscribers" in key for key in evidence.facts)
    assert "private note" not in repr(dict(evidence.facts))


def test_derived_evidence_adds_retention_after_acceptance(tmp_path: Path) -> None:
    settings = _settings(tmp_path, youtube_derived_metrics_compliance_accepted=True)
    performance, feedback = _seed(settings)

    evidence = build_evidence(
        settings,
        now=NOW,
        performance_store=performance,
        feedback_store=feedback,
        review_store=PerformanceReviewStore(settings=settings),
    )

    assert evidence.mode == "derived"
    assert evidence.facts["video.vid_aaaaaa.retention_pct"] == 71.0


def test_run_stores_a_cited_review_and_skips_unchanged_evidence(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    performance, feedback = _seed(settings)
    store = PerformanceReviewStore(settings=settings)
    calls: list[dict[str, Any]] = []
    caller = _caller(_result(["rejects.reason.weak_moment"]), calls)

    first = asyncio.run(
        run_review(settings, now=NOW, performance_store=performance,
                   feedback_store=feedback, review_store=store, caller=caller)
    )
    second = asyncio.run(
        run_review(settings, now=NOW, performance_store=performance,
                   feedback_store=feedback, review_store=store, caller=caller)
    )

    assert first.status == "stored" and first.review_id is not None
    assert second.status == "unchanged"
    assert len(calls) == 1
    assert calls[0]["purpose"] == "performance_review"
    latest = store.latest(derived_allowed=False)
    assert latest is not None and latest.proposals[0].status == "pending"


def test_disabled_and_empty_runs_make_no_request(tmp_path: Path) -> None:
    calls: list[dict[str, Any]] = []
    caller = _caller({}, calls)

    off = asyncio.run(run_review(_settings(tmp_path, performance_review_enabled=False), caller=caller))
    settings = _settings(tmp_path)
    empty = asyncio.run(
        run_review(settings, now=NOW,
                   performance_store=YouTubePerformanceStore(settings=settings),
                   feedback_store=FeedbackStore.from_settings(settings),
                   review_store=PerformanceReviewStore(settings=settings), caller=caller)
    )

    assert off.status == "disabled"
    assert empty.status == "nothing_to_review"
    assert calls == []


def test_uncited_or_unrated_claims_are_rejected_not_stored(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    performance, feedback = _seed(settings)
    store = PerformanceReviewStore(settings=settings)
    for parsed in (
        _result(["video.vid_aaaaaa.invented_metric"]),
        _result(["rejects.reason.weak_moment"], verdict="weak"),
        _result(["rejects.reason.weak_moment"], kind="metadata_playbook"),
    ):
        outcome = asyncio.run(
            run_review(settings, now=NOW, performance_store=performance,
                       feedback_store=feedback, review_store=store,
                       caller=_caller(parsed, []))
        )
        assert outcome.status == "invalid" and outcome.problems
    assert store.latest(derived_allowed=False) is None


def test_derived_verdicts_need_the_sample_floor(tmp_path: Path) -> None:
    settings = _settings(tmp_path, youtube_derived_metrics_compliance_accepted=True)
    performance, feedback = _seed(settings)
    evidence = build_evidence(
        settings, now=NOW, performance_store=performance, feedback_store=feedback,
        review_store=PerformanceReviewStore(settings=settings),
    )
    result = ReviewResult.model_validate(_result(["rejects.reason.weak_moment"], verdict="weak"))

    assert any("rated without" in problem for problem in validate_result(result, evidence))


def test_decisions_are_final_and_outcomes_feed_history(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    performance, feedback = _seed(settings)
    store = PerformanceReviewStore(settings=settings)
    asyncio.run(
        run_review(settings, now=NOW, performance_store=performance,
                   feedback_store=feedback, review_store=store,
                   caller=_caller(_result(["rejects.reason.weak_moment"]), []))
    )
    proposal = store.latest(derived_allowed=False).proposals[0]  # type: ignore[union-attr]

    assert not store.record_outcome(proposal.id, "helped")  # not approved yet
    assert store.decide(proposal.id, "deferred")
    assert store.decide(proposal.id, "approved")
    assert not store.decide(proposal.id, "rejected")
    assert store.record_outcome(proposal.id, "helped", "weak_moment rejects fell")
    assert not store.record_outcome(proposal.id, "harmed")
    assert store.history() == {("clip_selection", "approved", "helped"): 1}


def test_prune_folds_decisions_into_history_and_hides_stale_derived(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    performance, feedback = _seed(settings)
    store = PerformanceReviewStore(settings=settings)
    asyncio.run(
        run_review(settings, now=NOW, performance_store=performance,
                   feedback_store=feedback, review_store=store,
                   caller=_caller(_result(["rejects.reason.weak_moment"]), []))
    )
    proposal = store.latest(derived_allowed=False).proposals[0]  # type: ignore[union-attr]
    store.decide(proposal.id, "rejected")

    assert store.prune(now=NOW + timedelta(days=10)) == 0
    assert store.prune(now=NOW + timedelta(days=31)) == 1
    assert store.latest(derived_allowed=False) is None
    assert store.history() == {("clip_selection", "rejected", ""): 1}


def test_digest_section_shows_proposals_only_when_enabled(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    performance, feedback = _seed(settings)
    store = PerformanceReviewStore(settings=settings)
    asyncio.run(
        run_review(settings, now=NOW, performance_store=performance,
                   feedback_store=feedback, review_store=store,
                   caller=_caller(_result(["rejects.reason.weak_moment"]), []))
    )

    lines = render_review_lines(store.latest(derived_allowed=False))  # type: ignore[arg-type]
    digest = build_digest(settings, now=NOW, performance_review_store=store)

    assert any("[clip_selection]" in line and "pending" in line for line in lines)
    assert "Performance review" in digest.as_message()
    off = build_digest(
        _settings(tmp_path, performance_review_enabled=False), now=NOW,
        performance_review_store=store,
    )
    assert "Performance review" not in off.as_message()


def test_clip_length_outside_the_render_window_is_rejected(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    performance, feedback = _seed(settings)
    evidence = build_evidence(
        settings, now=NOW, performance_store=performance, feedback_store=feedback,
        review_store=PerformanceReviewStore(settings=settings),
    )
    keys = ["rejects.reason.weak_moment"]

    def check(change: str) -> list[str]:
        parsed = _result(keys)
        parsed["proposals"][0]["change"] = change
        return validate_result(ReviewResult.model_validate(parsed), evidence)

    assert any("render window" in p for p in check("Post more clips of about 20 to 23 seconds."))
    assert any("render window" in p for p in check("Try a clip length of 50 seconds."))
    assert check("Target a clip length of 32 to 38 seconds.") == []
    # A hook is not a clip length.
    assert check("Open on the rally in the first 3 seconds of the hook.") == []


def test_thin_samples_need_a_first_party_signal_or_an_experiment(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    performance, feedback = _seed(settings)
    evidence = build_evidence(
        settings, now=NOW, performance_store=performance, feedback_store=feedback,
        review_store=PerformanceReviewStore(settings=settings),
    )
    views_only = _result(["video.vid_aaaaaa.views_72h"])
    experiment = _result(["video.vid_aaaaaa.views_72h"], kind="register_experiment")

    assert any(
        "below the floor" in p
        for p in validate_result(ReviewResult.model_validate(views_only), evidence)
    )
    assert validate_result(ReviewResult.model_validate(experiment), evidence) == []
    assert validate_result(
        ReviewResult.model_validate(_result(["rejects.reason.weak_moment"])), evidence
    ) == []
