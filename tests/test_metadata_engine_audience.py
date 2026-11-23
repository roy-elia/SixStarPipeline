from metadata_engine.audience import AudienceSegment, audience_prompt, select_segment
from metadata_engine.writer import VideoContext


def test_two_players_is_matchup():
    assert select_segment(["alcaraz", "sinner"], "") is AudienceSegment.MATCHUP


def test_shot_word_with_player_is_shot_focus():
    assert select_segment(["alcaraz"], "Drop shot at the net") is AudienceSegment.SHOT_FOCUS


def test_alcaraz_only_is_fans():
    assert select_segment(["alcaraz"], "Great rally") is AudienceSegment.ALCARAZ_FANS


def test_no_players_is_general():
    assert select_segment([], "drop shot") is AudienceSegment.GENERAL


def test_prompt_carries_audience_line():
    ctx = VideoContext(players=["alcaraz"], audience=audience_prompt(AudienceSegment.GENERAL))
    assert "Target viewer: general." in ctx.as_prompt()
    assert "Target viewer" not in VideoContext(players=["alcaraz"]).as_prompt()


# Recording and reporting the segment ---------------------------------------------

from datetime import UTC, datetime, timedelta
from pathlib import Path

from metadata_engine import report
from metadata_engine.store import Store, VideoRecord

NOW = datetime(2026, 10, 24, 18, 0, tzinfo=UTC)


def _upload(store: Store, n: int, segment: str | None, *, views: int, backend: str = "claude") -> None:
    store.record_upload(
        thread_id=f"t{n}", render_id=f"r{n}", backend=backend, writer_model="m",
        writer_effort=None, playbook_version=None, writer_fallback_reason=None,
        pipeline_fallback_reason=None, title="t", description="d", hashtags=[], tags=[],
        now=NOW, audience_segment=segment,
    )
    store.link_upload(thread_id=f"t{n}", render_id=f"r{n}", video_id=f"v{n}", now=NOW)
    store.upsert_video(
        VideoRecord(
            video_id=f"v{n}", channel_id="UCmine", title="t", description="", tags=(),
            published_at=NOW - timedelta(days=10), duration_seconds=30, is_short=True,
            view_count=views, like_count=0, comment_count=0, fetched_at=NOW,
        )
    )


def test_old_database_gains_the_segment_column(tmp_path: Path) -> None:
    import sqlite3

    path = tmp_path / "old.sqlite3"
    Store(path).close()
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE uploads DROP COLUMN audience_segment")
    conn.commit()
    conn.close()
    store = Store(path)
    _upload(store, 1, "matchup", views=1000)
    assert store.uploads()[0]["audience_segment"] == "matchup"


def test_report_groups_claude_uploads_by_segment(tmp_path: Path) -> None:
    store = Store(tmp_path / "e.sqlite3")
    _upload(store, 1, "matchup", views=4000)  # 400/day
    _upload(store, 2, "matchup", views=2000)  # 200/day
    _upload(store, 3, "general", views=1000)  # 100/day
    _upload(store, 4, None, views=9000, backend="local")

    shown = report.build_report(store, now=NOW, derived_allowed=True)["by_segment"]
    assert shown == [
        {"segment": "general", "recorded": 1, "measurable_videos": 1, "median_views_per_day": 100.0},
        {"segment": "matchup", "recorded": 2, "measurable_videos": 2, "median_views_per_day": 300.0},
    ]
    hidden = report.build_report(store, now=NOW, derived_allowed=False)["by_segment"]
    assert all(row["median_views_per_day"] is None for row in hidden)
    assert "audience segment" in report.format_report(
        report.build_report(store, now=NOW, derived_allowed=True)
    )
