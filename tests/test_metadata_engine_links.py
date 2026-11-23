"""`report --check-links` and the unlinked-upload warning, on fake data."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from config import Settings
from metadata_engine import cli, report
from metadata_engine.store import Store, VideoRecord

NOW = datetime(2026, 10, 15, 18, 0, tzinfo=UTC)


def _row(store: Store, n: int, *, video_id: str | None, stats: bool, recorded: datetime = NOW) -> None:
    store.record_upload(
        thread_id=f"thread-{n}", render_id=f"render-{n}", backend="local", writer_model="m",
        writer_effort=None, playbook_version=None, writer_fallback_reason=None,
        pipeline_fallback_reason=None, title="t", description="d", hashtags=[], tags=[],
        now=recorded,
    )
    if video_id is None:
        return
    store.link_upload(thread_id=f"thread-{n}", render_id=f"render-{n}", video_id=video_id, now=NOW)
    if stats:
        store.upsert_video(
            VideoRecord(
                video_id=video_id, channel_id="UCmine", title="t", description="", tags=(),
                published_at=NOW - timedelta(days=10), duration_seconds=30, is_short=True,
                view_count=1000, like_count=0, comment_count=0, fetched_at=NOW,
            )
        )


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(tmp_path / "engine.sqlite3")


def test_all_linked(store: Store) -> None:
    for n in range(3):
        _row(store, n, video_id=f"v{n}", stats=True)
    result = report.check_links(store)
    assert (result["uploads"], result["linked"], result["linked_without_stats"]) == (3, 3, 0)
    assert result["unlinked"] == []
    assert report.build_report(store, now=NOW + timedelta(days=5), derived_allowed=True)["warnings"] == []


def test_some_unlinked_are_listed_by_thread_and_render(store: Store) -> None:
    _row(store, 1, video_id="v1", stats=True)
    _row(store, 2, video_id=None, stats=False)
    result = report.check_links(store)
    assert (result["uploads"], result["linked"]) == (2, 1)
    assert [(row["thread_id"], row["render_id"]) for row in result["unlinked"]] == [
        ("thread-2", "render-2")
    ]
    text = report.format_check_links(result)
    assert "thread-2  render-2" in text


def test_none_linked_warns_in_the_normal_report(store: Store) -> None:
    for n in range(2):
        _row(store, n, video_id=None, stats=False, recorded=NOW - timedelta(hours=30))
    result = report.check_links(store)
    assert (result["uploads"], result["linked"], len(result["unlinked"])) == (2, 0, 2)
    built = report.build_report(store, now=NOW, derived_allowed=True)
    assert len(built["warnings"]) == 1
    assert "2 recorded upload(s) older than 24 hours" in built["warnings"][0]
    assert "--check-links" in report.format_report(built).splitlines()[2]


def test_recent_unlinked_upload_does_not_warn(store: Store) -> None:
    _row(store, 1, video_id=None, stats=False, recorded=NOW - timedelta(hours=2))
    assert report.build_report(store, now=NOW, derived_allowed=True)["warnings"] == []


def test_linked_but_no_stats(store: Store) -> None:
    _row(store, 1, video_id="v1", stats=False)
    _row(store, 2, video_id="v2", stats=True)
    result = report.check_links(store)
    assert (result["linked"], result["linked_without_stats"]) == (2, 1)
    assert "next `collect`" in report.format_check_links(result)


def test_cli_check_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    config_path = tmp_path / "sources.yaml"
    config_path.write_text(f"storage:\n  database: {tmp_path / 'engine.sqlite3'}\n")
    monkeypatch.setattr(cli, "_pipeline_settings", lambda: Settings(_env_file=None))
    store = Store(tmp_path / "engine.sqlite3")
    _row(store, 1, video_id=None, stats=False)
    store.close()

    assert cli.main(["--config", str(config_path), "report", "--check-links", "--json", "--no-link"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["unlinked"][0]["render_id"] == "render-1"
