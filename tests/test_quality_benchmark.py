"""Focused tests for local quality benchmark persistence and reporting."""

from __future__ import annotations

import json
import sqlite3
import stat
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from review_quality import main
from services.quality_benchmark import (
    ComponentScore,
    QualityBenchmarkStore,
    QualityComponent,
    QualityReview,
    RejectionCode,
    RejectionReason,
    ReviewDecision,
    SourceExample,
)


def _review(
    source_id: str,
    *,
    decision: ReviewDecision = ReviewDecision.APPROVED,
    score: float = 80,
    reviewed_at: datetime | None = None,
) -> QualityReview:
    reasons = (
        (
            RejectionReason(
                RejectionCode.LOW_ACTION,
                QualityComponent.ACTION,
                "Not enough point play",
            ),
        )
        if decision is ReviewDecision.REJECTED
        else ()
    )
    return QualityReview(
        source=SourceExample(
            platform="tiktok",
            source_id=source_id,
            source_url=f"https://video.example/{source_id}?signature=private",
            origin_account="review_account",
            duration_seconds=35,
            view_count=10_000,
        ),
        decision=decision,
        scores=(ComponentScore(QualityComponent.ACTION, score),),
        rejection_reasons=reasons,
        reviewed_at=reviewed_at,
    )


def test_record_round_trip_deduplicates_and_sets_private_permissions(tmp_path) -> None:
    database = tmp_path / "private" / "quality.sqlite3"
    store = QualityBenchmarkStore(database)

    first = store.record(_review("same", score=90))
    second = store.record(
        _review("same", decision=ReviewDecision.REJECTED, score=20)
    )
    records = store.list_reviews()

    assert first.record_id == second.record_id
    assert len(records) == 1
    assert records[0].decision is ReviewDecision.REJECTED
    assert records[0].source.source_url == "https://video.example/same"
    assert stat.S_IMODE(database.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(database.stat().st_mode) == 0o600
    for suffix in ("-wal", "-shm"):
        sidecar = database.with_name(database.name + suffix)
        if sidecar.exists():
            assert stat.S_IMODE(sidecar.stat().st_mode) == 0o600


def test_rejects_symlink_database_and_export_destination(tmp_path) -> None:
    target = tmp_path / "target.sqlite3"
    target.touch()
    link = tmp_path / "quality.sqlite3"
    link.symlink_to(target)

    with pytest.raises(ValueError, match="symlink"):
        QualityBenchmarkStore(link)

    store = QualityBenchmarkStore(tmp_path / "real" / "quality.sqlite3")
    output_target = tmp_path / "report-target.json"
    output_target.touch()
    output_link = tmp_path / "report.json"
    output_link.symlink_to(output_target)
    with pytest.raises(ValueError, match="symlink"):
        store.export_report(output_link)


def test_sanitizes_urls_and_recognizable_tokens_before_persistence(tmp_path) -> None:
    database = tmp_path / "quality.sqlite3"
    token = "sk-proj-abcdefghijklmnopqrstuvwxyz123456"
    store = QualityBenchmarkStore(database)
    review = QualityReview(
        source=SourceExample(
            platform="youtube_shorts",
            source_id="source-1",
            source_url=f"https://user:{token}@cdn.example/video.mp4?api_key={token}",
            origin_account=f"Bearer {token}",
        ),
        decision=ReviewDecision.REJECTED,
        scores=(ComponentScore(QualityComponent.TECHNICAL, 30),),
        rejection_reasons=(
            RejectionReason(
                RejectionCode.OTHER,
                detail=f"provider secret={token}",
            ),
        ),
    )

    record = store.record(review)
    assert record.source.source_url == "https://cdn.example/video.mp4"
    assert token not in (record.source.origin_account or "")
    assert token not in (record.rejection_reasons[0].detail or "")
    with sqlite3.connect(database) as connection:
        persisted = " ".join(
            str(value)
            for row in connection.execute("SELECT * FROM quality_reviews")
            for value in row
        )
    assert token not in persisted


def test_retention_cap_keeps_newest_reviews(tmp_path) -> None:
    store = QualityBenchmarkStore(
        tmp_path / "quality.sqlite3", max_examples=3, retention_days=30
    )
    base = datetime.now(timezone.utc) - timedelta(days=1)
    for index in range(5):
        store.record(
            _review(
                f"source-{index}",
                reviewed_at=base + timedelta(minutes=index),
            )
        )

    records = store.list_reviews(limit=3)
    assert [record.source.source_id for record in records] == [
        "source-4",
        "source-3",
        "source-2",
    ]


def test_concurrent_records_are_transactional_and_bounded(tmp_path) -> None:
    store = QualityBenchmarkStore(
        tmp_path / "quality.sqlite3", max_examples=20, retention_days=30
    )

    with ThreadPoolExecutor(max_workers=8) as executor:
        records = list(
            executor.map(
                lambda index: store.record(_review(f"source-{index}")), range(60)
            )
        )

    assert len(records) == 60
    assert len(store.list_reviews(limit=20)) == 20


def test_report_and_export_contain_only_aggregate_results(tmp_path) -> None:
    store = QualityBenchmarkStore(tmp_path / "quality.sqlite3")
    store.record(_review("approved-private-id", score=90))
    store.record(
        _review(
            "rejected-private-id",
            decision=ReviewDecision.REJECTED,
            score=30,
        )
    )

    report = store.report().to_dict()
    output = store.export_report(tmp_path / "exports" / "report.json")
    exported = json.loads(output.read_text(encoding="utf-8"))

    assert report["approval_rate"] == 0.5
    assert report["average_scores"] == {"action": 60.0}
    assert report["rejection_counts"] == {"low_action": 1}
    assert exported == report
    assert "approved-private-id" not in output.read_text(encoding="utf-8")
    assert stat.S_IMODE(output.stat().st_mode) == 0o600


def test_review_validation_requires_scores_and_structured_rejection_reason() -> None:
    source = SourceExample(platform="tiktok", source_id="source")
    with pytest.raises(ValueError, match="component score"):
        QualityReview(source, ReviewDecision.APPROVED, ())
    with pytest.raises(ValueError, match="rejection reason"):
        QualityReview(
            source,
            ReviewDecision.REJECTED,
            (ComponentScore(QualityComponent.ACTION, 20),),
        )
    with pytest.raises(ValueError, match="requires detail"):
        RejectionReason(RejectionCode.OTHER)


def test_cli_records_lists_reports_and_exports_sanitized_json(tmp_path, capsys) -> None:
    database = tmp_path / "quality.sqlite3"
    assert main(
        [
            "--db",
            str(database),
            "record",
            "--platform",
            "tiktok",
            "--source-id",
            "cli-private-source",
            "--decision",
            "rejected",
            "--score",
            "action=25",
            "--reason",
            "low_action,action=Point is mostly cropped",
        ]
    ) == 0
    recorded = json.loads(capsys.readouterr().out)
    assert recorded["decision"] == "rejected"
    assert "cli-private-source" not in json.dumps(recorded)

    assert main(["--db", str(database), "list"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed[0]["rejection_reasons"][0]["code"] == "low_action"

    assert main(["--db", str(database), "report"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["total_reviews"] == 1

    output = tmp_path / "aggregate.json"
    assert main(
        ["--db", str(database), "export", "--output", str(output)]
    ) == 0
    capsys.readouterr()
    assert json.loads(output.read_text(encoding="utf-8"))["rejected"] == 1
