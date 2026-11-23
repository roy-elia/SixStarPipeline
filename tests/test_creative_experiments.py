"""Pre-registered creative experiments wait for settled, guarded evidence."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from config import Settings
from models import Platform
from services.creative_experiments import (
    CreativeExperimentStore,
    ExperimentRegistration,
)
from services.youtube_performance import (
    YouTubePerformanceSnapshot,
    YouTubePerformanceStore,
)


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        mock_mode=True,
        creative_experiment_enabled=True,
        youtube_performance_enabled=True,
        youtube_derived_metrics_compliance_accepted=True,
        creative_experiment_ledger_path=(
            tmp_path / "runs" / "creative_experiments.sqlite"
        ),
        creative_experiment_minimum_posts_per_variant=2,
        creative_subscriber_conversion_target=0.001,
        creative_retention_guardrail=0.75,
        _env_file=None,
    )


def _approved_store(settings: Settings) -> CreativeExperimentStore:
    store = CreativeExperimentStore(settings)
    store.preregister(
        ExperimentRegistration(
            experiment_id=settings.creative_experiment_id,
            hypothesis="Grounded analysis improves subscriber conversion.",
            primary_metric="subscriber_conversion",
            minimum_posts_per_variant=settings.creative_experiment_minimum_posts_per_variant,
            guardrail_metric="retention",
            guardrail_threshold=settings.creative_retention_guardrail,
            stop_rule="Stop at the preregistered sample or on a guardrail breach.",
        )
    )
    store.approve(settings.creative_experiment_id, approved_by="operator")
    return store


def test_experiment_reports_winner_only_after_each_variant_is_settled(
    tmp_path: Path,
) -> None:
    store = _approved_store(_settings(tmp_path))
    published_at = datetime(2026, 9, 1, tzinfo=timezone.utc)
    rows = [
        ("highlight", "video-h1", 1000, 1, 80.0),
        ("highlight", "video-h2", 1000, 1, 80.0),
        ("analysis", "video-a1", 1000, 3, 85.0),
        ("analysis", "video-a2", 1000, 3, 85.0),
    ]
    for index, (variant, video_id, views, subscribers, retention) in enumerate(rows):
        assert store.record_publication(
            experiment_id="analysis-edit-v1",
            variant=variant,
            thread_id=f"thread-{index}",
            video_id=video_id,
            source_key=f"source-{index}",
            origin_account="source_account",
            hook_text="Alcaraz redirects the rally",
            published_at=published_at + timedelta(minutes=index),
        )
        assert store.record_outcome(
            video_id=video_id,
            views=views,
            subscribers_gained=subscribers,
            average_view_percentage=retention,
            comments=10,
            settled_at=published_at + timedelta(hours=72, minutes=index),
        )

    summary = store.summary()

    assert summary["status"] == "ready"
    assert summary["winner"] == "analysis"
    assert summary["variants"]["highlight"]["subscriber_conversion"] == 0.001
    assert summary["variants"]["highlight"]["conversion_target_met"] is True
    assert summary["variants"]["analysis"]["retention"] == 0.85
    assert not store.record_outcome(
        video_id="video-a1",
        views=10,
        subscribers_gained=10,
        average_view_percentage=1,
        comments=10,
    )


def test_retention_guardrail_prevents_a_low_quality_winner(tmp_path: Path) -> None:
    settings = _settings(tmp_path).model_copy(
        update={"creative_experiment_minimum_posts_per_variant": 2}
    )
    store = _approved_store(settings)
    instant = datetime(2026, 9, 1, tzinfo=timezone.utc)
    for variant in ("highlight", "analysis"):
        for number in range(2):
            video_id = f"{variant}-{number}"
            store.record_publication(
                experiment_id=settings.creative_experiment_id,
                variant=variant,
                thread_id=f"thread-{video_id}",
                video_id=video_id,
                source_key=f"source-{video_id}",
                origin_account="account",
                hook_text="Grounded tennis hook",
                published_at=instant,
            )
            store.record_outcome(
                video_id=video_id,
                views=1000,
                subscribers_gained=10 if variant == "analysis" else 2,
                average_view_percentage=50.0 if variant == "analysis" else 80.0,
                comments=10,
                settled_at=instant + timedelta(hours=72),
            )

    summary = store.summary()

    assert summary["status"] == "ready"
    assert summary["winner"] == "highlight"


def test_settled_youtube_snapshot_attaches_to_its_registered_variant(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path).model_copy(
        update={
            "youtube_performance_ledger_path": (
                tmp_path / "runs" / "youtube_performance.sqlite"
            )
        }
    )
    experiments = _approved_store(settings)
    published_at = datetime(2026, 9, 1, tzinfo=timezone.utc)
    experiments.record_publication(
        experiment_id=settings.creative_experiment_id,
        variant="analysis",
        thread_id="thread-one",
        video_id="VideoOne123",
        source_key="tiktok:one",
        origin_account="source",
        hook_text="Alcaraz redirects the rally",
        published_at=published_at,
    )

    YouTubePerformanceStore(settings).record(
        YouTubePerformanceSnapshot(
            video_id="VideoOne123",
            thread_id="thread-one",
            source_platform=Platform.TIKTOK,
            source_key="tiktok:one",
            window_hours=72,
            published_at=published_at,
            fetched_at=published_at + timedelta(hours=72),
            views=2_000,
            likes=100,
            comments=20,
            analytics_views=2_000,
            average_view_percentage=82.0,
            subscribers_gained=4,
            metrics_source="analytics_window",
        )
    )

    analysis = experiments.summary()["variants"]["analysis"]
    assert analysis["settled"] == 1
    assert analysis["views"] == 2_000
    assert analysis["retention"] == 0.82


def test_experiment_keeps_raw_counts_but_suppresses_derived_results_without_acceptance(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path).model_copy(
        update={"youtube_derived_metrics_compliance_accepted": False}
    )
    store = _approved_store(settings)
    instant = datetime(2026, 9, 1, tzinfo=timezone.utc)
    store.record_publication(
        experiment_id=settings.creative_experiment_id,
        variant="analysis",
        thread_id="thread-blocked",
        video_id="video-blocked",
        source_key="source-blocked",
        origin_account="source",
        hook_text="Grounded tennis analysis",
        published_at=instant,
    )
    store.record_outcome(
        video_id="video-blocked",
        views=1_000,
        subscribers_gained=4,
        average_view_percentage=82.0,
        comments=12,
        settled_at=instant + timedelta(hours=72),
    )

    summary = store.summary()

    assert summary["variants"]["analysis"]["views"] == 1_000
    assert summary["variants"]["analysis"]["subscribers"] == 4
    assert summary["variants"]["analysis"]["subscriber_conversion"] is None
    assert summary["variants"]["analysis"]["retention"] is None
    assert summary["winner"] is None
    assert summary["derived_metrics_available"] is False


def test_experiment_requires_preregistration_and_explicit_approval(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    store = CreativeExperimentStore(settings)
    assert store.summary()["status"] == "preregistration_required"
    registration = ExperimentRegistration(
        experiment_id=settings.creative_experiment_id,
        hypothesis="Grounded analysis improves subscriber conversion.",
        primary_metric="subscriber_conversion",
        minimum_posts_per_variant=2,
        guardrail_metric="retention",
        guardrail_threshold=0.75,
        stop_rule="Stop after two settled posts per variant or a guardrail breach.",
    )
    store.preregister(registration)
    assert store.summary()["status"] == "awaiting_approval"
    with pytest.raises(ValueError, match="not explicitly approved"):
        store.record_publication(
            experiment_id=settings.creative_experiment_id,
            variant="analysis",
            thread_id="blocked",
            video_id="blocked",
            source_key="source",
            origin_account="account",
            hook_text="Grounded hook",
        )
    store.approve(settings.creative_experiment_id, approved_by="operator")
    assert store.summary()["status"] == "collecting"


def test_manual_review_experiment_measures_without_youtube_derived_metrics(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path).model_copy(
        update={"youtube_derived_metrics_compliance_accepted": False}
    )
    store = CreativeExperimentStore(settings)
    store.preregister(
        ExperimentRegistration(
            experiment_id="manual-quality-v1",
            hypothesis="Grounded analysis improves blinded human quality scores.",
            primary_metric="human_quality_score",
            minimum_posts_per_variant=2,
            guardrail_metric="approval_rate",
            guardrail_threshold=0.75,
            stop_rule="Stop after two reviewed artifacts per variant.",
            measurement_mode="manual_review",
        )
    )
    store.approve("manual-quality-v1", approved_by="operator")
    for variant, scores in {"highlight": (3.0, 4.0), "analysis": (4.5, 5.0)}.items():
        for index, score in enumerate(scores):
            assert store.record_manual_review(
                experiment_id="manual-quality-v1",
                variant=variant,
                artifact_id=f"{variant}-{index}",
                reviewer="reviewer-one",
                quality_score=score,
                approved=True,
                rights_ok=True,
            )

    summary = store.summary(experiment_id="manual-quality-v1")

    assert summary["status"] == "ready"
    assert summary["measurement_mode"] == "manual_review"
    assert summary["winner"] == "analysis"
    assert summary["derived_metrics_available"] is False
