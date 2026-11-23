"""Engine bookkeeping failures never fail or delay the optimizer.

Each case breaks the metadata engine's storage or config and checks that
``optimize_node`` returns exactly the metadata it returns when recording works,
with the failure logged as a warning.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest

import graph as pipeline_graph
from config import Settings
from metadata_engine import store as store_module
from metadata_engine import uploads
from metadata_engine.store import Store
from models import (
    CreativeBrief,
    OptimizedMetadata,
    PipelineState,
    Platform,
    RenderedAsset,
    RenderProvider,
    SourceVideoAsset,
    VideoEditClip,
)

REPLY = {
    "title": "Alcaraz rips return winner 🔥",
    "caption": "Alcaraz rips the return.\nThe footwork sets it up.",
    "tags": ["alcaraz"],
    "hashtags": ["#Alcaraz", "#tennis", "#shorts"],
}


def _state() -> PipelineState:
    source = SourceVideoAsset(
        platform=Platform.TIKTOK,
        origin_account="example_creator_i",
        video_url="https://cdn.example.com/source.mp4",
        view_count=100_000,
        comment_count=2_000,
        save_count=3_000,
        audio_id="sound-1",
        raw_transcript="Alcaraz rips a return winner from deep.",
    )
    return PipelineState(
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        target_accounts=["example_creator_i"],
        scouted_videos=[source],
        active_brief=CreativeBrief(
            source=source,
            hook_text="Alcaraz return winner",
            clips=[VideoEditClip(start_time=0, end_time=30, overlay_text=None)],
            fact_checks=[],
        ),
        render_output=RenderedAsset(
            provider=RenderProvider.REMOTION,
            render_id="render-failsafe",
            output_path="runs/render-failsafe/video.mp4",
            content_sha256="f" * 64,
        ),
    )


def _optimize(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    config_text: str | None = None,
    backend: str = "local",
) -> dict[str, Any]:
    config_path = tmp_path / "sources.yaml"
    config_path.write_text(
        config_text
        if config_text is not None
        else f"storage:\n  database: {tmp_path / 'engine.sqlite3'}\n  playbook_dir: {tmp_path / 'pb'}\n"
    )

    class Llm:
        async def ainvoke(self, _prompt: object) -> OptimizedMetadata:
            return OptimizedMetadata(platform=Platform.YOUTUBE_SHORTS, **REPLY)

    settings = Settings(
        mock_mode=True,
        mock_optimizer=False,
        llm_provider="ollama",
        audit_enabled=False,
        audit_runs_dir=tmp_path,
        metadata_engine_config_path=config_path,
        metadata_writer_claude_routes="tiktok_to_youtube" if backend == "claude" else "",
        youtube_derived_metrics_compliance_accepted=True,
        _env_file=None,
    )
    monkeypatch.setattr(pipeline_graph, "create_structured_llm", lambda *_a, **_k: Llm())
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)
    monkeypatch.setattr(pipeline_graph, "_audit_thread_id", lambda: "thread-failsafe")
    return asyncio.run(pipeline_graph.optimize_node(_state()))


@pytest.fixture
def baseline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    """The update optimize_node returns when recording works."""

    (tmp_path / "ok").mkdir()
    update = _optimize(monkeypatch, tmp_path / "ok")
    assert len(Store(tmp_path / "ok" / "engine.sqlite3").uploads()) == 1
    return update


def _assert_unchanged(update: dict[str, Any], baseline: dict[str, Any]) -> None:
    assert update["optimized_metadata"] == baseline["optimized_metadata"]
    assert update["logs"] == baseline["logs"]
    assert update["current_stage"] == baseline["current_stage"]


def test_database_that_raises(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, baseline: dict, caplog: pytest.LogCaptureFixture
) -> None:
    class BrokenStore:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(uploads, "Store", BrokenStore)
    with caplog.at_level(logging.WARNING):
        update = _optimize(monkeypatch, tmp_path)
    _assert_unchanged(update, baseline)
    assert "disk I/O error" in caplog.text


def test_locked_database_neither_fails_nor_waits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, baseline: dict, caplog: pytest.LogCaptureFixture
) -> None:
    database = tmp_path / "engine.sqlite3"
    Store(database).close()
    holder = sqlite3.connect(database)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        with caplog.at_level(logging.WARNING):
            started = time.monotonic()
            update = _optimize(monkeypatch, tmp_path)
            elapsed = time.monotonic() - started
    finally:
        holder.rollback()
        holder.close()
    _assert_unchanged(update, baseline)
    assert "locked" in caplog.text
    # SQLite's default busy timeout is 5 s; the recorder must not sit on it.
    assert elapsed < 3.0


def test_database_missing_its_table(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, baseline: dict, caplog: pytest.LogCaptureFixture
) -> None:
    # A schema that never creates the uploads table, as if the file were from
    # an older or foreign build.
    monkeypatch.setattr(store_module, "SCHEMA", "CREATE TABLE IF NOT EXISTS channels (channel_id TEXT, role TEXT);")
    with caplog.at_level(logging.WARNING):
        update = _optimize(monkeypatch, tmp_path)
    _assert_unchanged(update, baseline)
    assert "no such table" in caplog.text


@pytest.mark.parametrize(
    "config_text",
    [
        "storage: [unclosed\n",          # YAML syntax error
        "collector:\n  daily_quota_budget: {a: 1}\n",  # wrong value type
    ],
)
def test_broken_engine_config_is_logged_not_raised(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    baseline: dict,
    caplog: pytest.LogCaptureFixture,
    config_text: str,
) -> None:
    with caplog.at_level(logging.WARNING):
        update = _optimize(monkeypatch, tmp_path, config_text=config_text)
    _assert_unchanged(update, baseline)
    assert "metadata engine" in caplog.text


def test_broken_config_with_claude_backend_falls_back_to_local(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, baseline: dict, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        update = _optimize(monkeypatch, tmp_path, config_text="storage: [unclosed\n", backend="claude")
    # Same metadata as the local path; only the log line names the fallback.
    assert update["optimized_metadata"] == baseline["optimized_metadata"]
    assert "fell back to the local model (config_error)" in update["logs"][-1]


def test_claude_key_unavailable_on_linux_falls_back_unchanged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, baseline: dict
) -> None:
    """The VM has no key store: the writer fails closed and the run carries on."""

    from metadata_engine import claude as engine_claude
    from services.anthropic_errors import AnthropicCallFailed

    calls: list[str] = []

    async def no_key(**kwargs: Any) -> Any:
        calls.append(kwargs["purpose"])
        raise AnthropicCallFailed("key_unavailable", "no key store on Linux")

    monkeypatch.setattr(engine_claude, "call_claude_structured", no_key)
    (tmp_path / "pb").mkdir()
    (tmp_path / "pb" / "playbook.md").write_text("# Playbook")
    update = _optimize(monkeypatch, tmp_path, backend="claude")

    assert calls == ["metadata_writer"]
    assert update["optimized_metadata"] == baseline["optimized_metadata"]
    assert "fell back to the local model (key_unavailable)" in update["logs"][-1]
    (row,) = Store(tmp_path / "engine.sqlite3").uploads()
    assert (row["backend"], row["writer_fallback_reason"]) == ("local_fallback", "key_unavailable")


def test_a_stuck_claude_writer_gives_up_at_the_total_deadline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, baseline: dict
) -> None:
    """The local path must start within writer.total_seconds, not minutes later."""

    import time

    from metadata_engine import claude as engine_claude

    async def stuck(**_kwargs: Any) -> Any:
        await asyncio.sleep(30)

    monkeypatch.setattr(engine_claude, "call_claude_structured", stuck)
    (tmp_path / "pb").mkdir()
    (tmp_path / "pb" / "playbook.md").write_text("# Playbook")
    config_text = (
        f"storage:\n  database: {tmp_path / 'engine.sqlite3'}\n  playbook_dir: {tmp_path / 'pb'}\n"
        "writer:\n  timeout_seconds: 0.1\n  total_seconds: 0.2\n"
    )
    started = time.monotonic()
    update = _optimize(monkeypatch, tmp_path, config_text=config_text, backend="claude")

    assert time.monotonic() - started < 5
    assert update["optimized_metadata"] == baseline["optimized_metadata"]
    assert "fell back to the local model (timeout)" in update["logs"][-1]


def test_writer_total_deadline_cannot_undercut_one_request() -> None:
    from metadata_engine.settings import ConfigError, WriterConfig

    with pytest.raises(ConfigError, match="total_seconds"):
        WriterConfig(timeout_seconds=30, total_seconds=10)
