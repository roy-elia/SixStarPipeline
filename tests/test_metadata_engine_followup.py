"""Rule flags, backend recording, the own-Shorts report, and smoke-test.

Fake API clients only; nothing here reaches YouTube or Claude.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

import graph as pipeline_graph
from config import Settings
from metadata_engine import analyst, cli, collector, report, uploads
from metadata_engine import claude as engine_claude
from metadata_engine import writer as engine_writer
from metadata_engine.claude import ClaudeCallFailed
from metadata_engine.settings import EngineConfig, StorageConfig
from metadata_engine.store import Store, VideoRecord
from metadata_engine.writer import MetadataWriter, WriteOutcome, WrittenMetadata
from metadata_engine.youtube_api import QuotaMeter, YouTubeClient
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
from services import youtube_metadata_rules as rules_module
from services.youtube_metadata_rules import youtube_rules

NOW = datetime(2026, 10, 15, 18, 0, tzinfo=UTC)
FLAGS = (
    "youtube_rule_title_pattern",
    "youtube_rule_two_line_description",
    "youtube_rule_no_questions",
    "youtube_rule_reach_expansion",
)


# Fakes ----------------------------------------------------------------------


def _result(text: str, *, cache_read: int = 0, cache_write: int = 900) -> SimpleNamespace:
    return SimpleNamespace(
        parsed=json.loads(text),
        text=text,
        model="claude-sonnet-5-5",
        stop_reason="end_turn",
        cost_usd=Decimal("0.0042"),
        input_tokens=120,
        output_tokens=300,
        cache_creation_input_tokens=cache_write,
        cache_read_input_tokens=cache_read,
    )


class FakeAdapter:
    """Stands in for the pipeline's call_claude_structured."""

    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return self.replies.pop(0)


@pytest.fixture
def adapter(monkeypatch: pytest.MonkeyPatch):
    def install(*replies: Any) -> FakeAdapter:
        fake = FakeAdapter(*replies)
        monkeypatch.setattr(engine_claude, "call_claude_structured", fake)
        return fake

    return install


def _config(tmp_path: Path) -> EngineConfig:
    return EngineConfig(
        storage=StorageConfig(database=tmp_path / "engine.sqlite3", playbook_dir=tmp_path / "pb")
    )


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    config_path = tmp_path / "sources.yaml"
    if not config_path.exists():
        config_path.write_text(
            f"storage:\n  database: {tmp_path / 'engine.sqlite3'}\n  playbook_dir: {tmp_path / 'pb'}\n"
        )
    values: dict[str, Any] = {
        "mock_mode": True,
        "mock_optimizer": False,
        "llm_provider": "ollama",
        "audit_enabled": False,
        "audit_runs_dir": tmp_path,
        "metadata_engine_config_path": config_path,
        "anthropic_spend_ledger_path": tmp_path / "api_spend.sqlite",
        "youtube_derived_metrics_compliance_accepted": True,
        "_env_file": None,
        **overrides,
    }
    return Settings(**values)


# 1. Rules module --------------------------------------------------------------


def test_flag_defaults_equal_current_behaviour(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    assert all(getattr(settings, flag) is True for flag in FLAGS)
    assert youtube_rules(settings) == youtube_rules(None)
    assert all(rule.enabled for rule in youtube_rules(settings).rules)
    # The pipeline reads its numbers from the rules module.
    assert pipeline_graph.YOUTUBE_CAPTION_MAX_LINES == rules_module.CAPTION_LINES == 2
    assert pipeline_graph.YOUTUBE_HASHTAG_COUNT == rules_module.HASHTAG_COUNT == 5
    assert pipeline_graph.YOUTUBE_TAG_COUNT == rules_module.TAG_COUNT == 10


def test_rule_text_follows_each_flag(tmp_path: Path) -> None:
    on = youtube_rules(_settings(tmp_path)).writer_text()
    off = youtube_rules(_settings(tmp_path, youtube_rule_title_pattern=False)).writer_text()
    assert "4 or 5 words" in on and "4 or 5 words" not in off
    assert "any length up to 100 characters" in off
    assert "title_pattern=off" in off and "title_pattern=on" in on
    # Only the switched rule's line changes.
    assert [line for line in on.splitlines() if "Title:" not in line and "switches" not in line] == [
        line for line in off.splitlines() if "Title:" not in line and "switches" not in line
    ]


def test_writer_and_analyst_prompts_read_the_same_rule_data(tmp_path: Path) -> None:
    rules = youtube_rules(_settings(tmp_path, youtube_rule_no_questions=False))
    config = _config(tmp_path)

    writer = MetadataWriter(config, _settings(tmp_path), "pb", house_rules=rules.writer_text())
    assert rules.writer_text() in writer.system
    assert "Questions are allowed" in writer.system

    message = analyst.user_message({"videos": 0}, {"top": [], "bottom": []}, rules.as_data())
    data = json.loads(message.split("\n", 1)[1].split("\n\nComputed statistics")[0])
    enabled = {rule["key"]: rule["enabled"] for rule in data["switchable_rules"]}
    assert enabled == {
        "title_pattern": True,
        "two_line_description": True,
        "no_questions": False,
        "reach_expansion": True,
    }
    assert analyst.APPLIES_HEADING in analyst.SYSTEM_PROMPT
    assert analyst.RULE_CHANGE_HEADING in analyst.SYSTEM_PROMPT


def _seed_competitors(store: Store) -> None:
    for channel in ("UCa", "UCb"):
        store.upsert_channel(
            channel_id=channel, seed=channel, title=channel, uploads_playlist_id="UU",
            subscriber_count=None, now=NOW,
        )
        for index, views in enumerate((9000, 3000, 1000)):
            store.upsert_video(
                VideoRecord(
                    video_id=f"{channel}{index}", channel_id=channel, title=f"Clip {index}",
                    description="x", tags=(), published_at=NOW - timedelta(days=10),
                    duration_seconds=30, is_short=True, view_count=views, like_count=0,
                    comment_count=0, fetched_at=NOW,
                )
            )


def test_analyst_requires_both_playbook_sections(tmp_path: Path, adapter) -> None:
    config = _config(tmp_path)
    store = Store(config.storage.database)
    _seed_competitors(store)
    one_section = json.dumps(
        {"playbook_markdown": "# Playbook\n## Applies under current rules\n- Keep it short (n=6)."}
    )
    fake = adapter(_result(one_section), _result(one_section))

    with pytest.raises(ClaudeCallFailed, match="missing_sections"):
        asyncio.run(
            analyst.analyze(
                config, store, _settings(tmp_path), rules=youtube_rules(None), clock=lambda: NOW
            )
        )
    assert "missing these headings" in fake.calls[1]["user_content"][0]["text"]


# 2/3. Flags in the pipeline -----------------------------------------------------


def _state(destination: Platform = Platform.YOUTUBE_SHORTS) -> PipelineState:
    source = SourceVideoAsset(
        platform=Platform.TIKTOK if destination == Platform.YOUTUBE_SHORTS else Platform.YOUTUBE_SHORTS,
        origin_account="example_creator_i",
        video_url="https://cdn.example.com/source.mp4",
        view_count=100_000,
        comment_count=2_000,
        save_count=3_000,
        audio_id="sound-1",
        raw_transcript="Alcaraz rips a return winner from deep.",
    )
    brief = CreativeBrief(
        source=source,
        hook_text="Alcaraz return winner",
        clips=[VideoEditClip(start_time=0, end_time=30, overlay_text=None)],
        fact_checks=[],
    )
    return PipelineState(
        source_platform=source.platform,
        destination_platform=destination,
        target_accounts=["example_creator_i"],
        scouted_videos=[source],
        active_brief=brief,
        render_output=RenderedAsset(
            provider=RenderProvider.REMOTION,
            render_id="render-flags",
            output_path="runs/render-flags/video.mp4",
            content_sha256="e" * 64,
        ),
    )


LOCAL_REPLY = {
    "title": "Alcaraz rips a huge return winner from deep today",
    "caption": "Alcaraz rips the return.\nCan you believe that?\nThe footwork sets it up.\nWatch the finish.",
    "tags": ["alcaraz", "return winner"],
    "hashtags": ["#Alcaraz", "#returnwinner", "#shorts"],
}


def _optimize(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **flags: bool) -> OptimizedMetadata:
    class Llm:
        async def ainvoke(self, _prompt: object) -> OptimizedMetadata:
            return OptimizedMetadata(platform=Platform.YOUTUBE_SHORTS, **LOCAL_REPLY)

    monkeypatch.setattr(pipeline_graph, "create_structured_llm", lambda *_a, **_k: Llm())
    settings = _settings(tmp_path, **flags)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)
    update = asyncio.run(pipeline_graph.optimize_node(_state()))
    return OptimizedMetadata.model_validate(update["optimized_metadata"]["youtube_shorts"])


@pytest.mark.parametrize(
    ("flag", "changed"),
    [
        ("youtube_rule_title_pattern", {"title"}),
        ("youtube_rule_two_line_description", {"caption"}),
        ("youtube_rule_no_questions", {"title", "caption"}),
        ("youtube_rule_reach_expansion", {"tags", "hashtags"}),
    ],
)
def test_each_flag_changes_only_its_own_fields(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, flag: str, changed: set[str]
) -> None:
    default = _optimize(monkeypatch, tmp_path).model_dump()
    relaxed = _optimize(monkeypatch, tmp_path, **{flag: False}).model_dump()
    differing = {key for key in default if default[key] != relaxed[key]}
    assert differing <= changed
    assert differing, f"{flag} off changed nothing"


def test_relaxed_rules_keep_what_the_writer_wrote(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    relaxed = _optimize(
        monkeypatch,
        tmp_path,
        youtube_rule_title_pattern=False,
        youtube_rule_two_line_description=False,
        youtube_rule_no_questions=False,
        youtube_rule_reach_expansion=False,
    )
    assert relaxed.title == LOCAL_REPLY["title"]
    assert relaxed.caption == LOCAL_REPLY["caption"]
    assert relaxed.hashtags == LOCAL_REPLY["hashtags"]
    assert relaxed.tags == LOCAL_REPLY["tags"]


def test_tiktok_ignores_the_youtube_flags(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def run(**flags: bool) -> dict:
        class Llm:
            async def ainvoke(self, _prompt: object) -> OptimizedMetadata:
                return OptimizedMetadata(
                    platform=Platform.TIKTOK, title="Alcaraz return?", caption="Alcaraz rips it.",
                    tags=["alcaraz"], hashtags=["#Alcaraz"],
                )

        monkeypatch.setattr(pipeline_graph, "create_structured_llm", lambda *_a, **_k: Llm())
        settings = _settings(tmp_path, **flags)
        monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)
        return asyncio.run(pipeline_graph.optimize_node(_state(Platform.TIKTOK)))["optimized_metadata"]

    assert run() == run(**{flag: False for flag in FLAGS})


# 1. Backend recording -------------------------------------------------------------


def _recorded(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    backend: str,
    outcome: WriteOutcome | None,
    **overrides: Any,
) -> list:
    monkeypatch.setattr(pipeline_graph, "_audit_thread_id", lambda: "thread-1")

    class Llm:
        async def ainvoke(self, _prompt: object) -> OptimizedMetadata:
            return OptimizedMetadata(platform=Platform.YOUTUBE_SHORTS, **LOCAL_REPLY)

    monkeypatch.setattr(pipeline_graph, "create_structured_llm", lambda *_a, **_k: Llm())
    settings = _settings(tmp_path, metadata_writer_claude_routes="tiktok_to_youtube" if backend == "claude" else "", **overrides)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)
    if outcome is not None:
        async def fake_write(*_args: Any, **_kwargs: Any) -> WriteOutcome:
            return outcome

        monkeypatch.setattr(engine_writer, "write_with_fallback", fake_write)
    asyncio.run(pipeline_graph.optimize_node(_state()))
    store = Store(tmp_path / "engine.sqlite3")
    return store.uploads()


def test_local_backend_is_recorded_with_the_published_description(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (row,) = _recorded(monkeypatch, tmp_path, "local", None)
    assert row["backend"] == "local"
    assert row["writer_model"] == "qwen2.5:7b"
    assert row["writer_effort"] is None and row["playbook_version"] is None
    assert (row["thread_id"], row["render_id"]) == ("thread-1", "render-flags")
    hashtags = json.loads(row["hashtags_json"])
    # Description as the publisher builds it: caption, blank line, hashtag line.
    assert row["description"].split("\n\n")[1].startswith(" ".join(hashtags))
    assert row["youtube_video_id"] is None


def test_local_row_names_the_anthropic_model_when_the_optimizer_runs_on_claude(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (row,) = _recorded(monkeypatch, tmp_path, "local", None, llm_provider="anthropic")
    assert row["backend"] == "local"
    assert row["writer_model"] == Settings(_env_file=None).anthropic_text_model


def test_claude_backend_and_fallback_are_labelled(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    draft = WrittenMetadata(
        title="Alcaraz rips return winner 🔥",
        description="Alcaraz rips the return from deep.\nThe footwork sets it up.",
        hashtags=["#tennis", "#Alcaraz", "#shorts"],
        tags=["alcaraz", "return winner"],
    )
    ok = WriteOutcome(
        metadata=draft, attempts=1, model="claude-sonnet-5-5", effort="medium",
        playbook_version="playbook-20261012T220000Z.md",
    )
    (tmp_path / "a").mkdir()
    (row,) = _recorded(monkeypatch, tmp_path / "a", "claude", ok)
    assert row["backend"] == "claude"
    assert (row["writer_model"], row["writer_effort"]) == ("claude-sonnet-5-5", "medium")
    assert row["playbook_version"] == "playbook-20261012T220000Z.md"
    assert row["audience_segment"] in {"alcaraz_fans", "matchup", "shot_focus", "general"}

    failed = WriteOutcome(metadata=None, fallback_reason="refusal", attempts=1)
    (tmp_path / "b").mkdir()
    (row,) = _recorded(monkeypatch, tmp_path / "b", "claude", failed)
    assert row["backend"] == "local_fallback"
    assert row["writer_fallback_reason"] == "refusal"
    assert row["writer_model"] == "qwen2.5:7b"
    assert row["audience_segment"] is not None


def test_test_runs_are_not_recorded(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    class Llm:
        async def ainvoke(self, _prompt: object) -> OptimizedMetadata:
            return OptimizedMetadata(platform=Platform.YOUTUBE_SHORTS, **LOCAL_REPLY)

    monkeypatch.setattr(pipeline_graph, "create_structured_llm", lambda *_a, **_k: Llm())
    asyncio.run(pipeline_graph.optimize_node(_state()))  # thread id "local"
    assert not (tmp_path / "engine.sqlite3").exists()


def test_recorder_never_raises(tmp_path: Path) -> None:
    assert uploads.record_from_pipeline(
        tmp_path / "x.sqlite3", thread_id="t", render_id="r", backend="nonsense",
        writer_model=None, writer_effort=None, playbook_version=None,
        writer_fallback_reason=None, pipeline_fallback_reason=None, metadata=None,
    ) is False


def test_link_uploads_from_publish_ledger(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    store = Store(tmp_path / "e.sqlite3")
    store.record_upload(
        thread_id="t1", render_id="r1", backend="local", writer_model="m", writer_effort=None,
        playbook_version=None, writer_fallback_reason=None, pipeline_fallback_reason=None,
        title="t", description="d", hashtags=[], tags=[], now=NOW,
    )

    class FakeLedger:
        def __init__(self, settings: Any) -> None:
            pass

        def successful_publications(self, *, destination_platform: Platform, limit: int) -> list[dict]:
            assert destination_platform == Platform.YOUTUBE_SHORTS
            return [
                {"thread_id": "t1", "render_id": "r1", "publication_id": "vid123"},
                {"thread_id": "t9", "render_id": "r9", "publication_id": "other"},
                {"thread_id": "t2", "render_id": "r2", "publication_id": None},
            ]

    import services.publish_ledger as ledger_module

    monkeypatch.setattr(ledger_module, "PublishLedger", FakeLedger)
    published = uploads.published_youtube_videos(object())
    assert uploads.link_uploads(store, published, clock=lambda: NOW) == 1
    assert store.uploads()[0]["youtube_video_id"] == "vid123"
    assert uploads.link_uploads(store, published, clock=lambda: NOW) == 0  # idempotent


# 1. Own channel and the report ------------------------------------------------------


def test_collect_snapshots_own_channel_but_analyst_ignores_it(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[-1]
        if name == "channels":
            return httpx.Response(200, json={"items": [{
                "id": "UCmine", "snippet": {"title": "Mine"},
                "contentDetails": {"relatedPlaylists": {"uploads": "UUmine"}}, "statistics": {},
            }]})
        if name == "playlistItems":
            return httpx.Response(200, json={"items": [{"contentDetails": {"videoId": "v1"}}]})
        return httpx.Response(200, json={"items": [{
            "id": "v1",
            "snippet": {"channelId": "UCmine", "title": "Mine", "description": "",
                        "publishedAt": "2026-10-01T12:00:00Z"},
            "contentDetails": {"duration": "PT30S"}, "statistics": {"viewCount": "700"},
        }]})

    store = Store(tmp_path / "e.sqlite3")
    config = EngineConfig(own_channel="@mine")
    meter = QuotaMeter(store=store, budget=100, command="collect", clock=lambda: NOW)
    client = YouTubeClient("k", meter, http=httpx.Client(transport=httpx.MockTransport(handler)))
    summary = collector.collect(config, store, client, clock=lambda: NOW)

    assert summary.videos_new == 1
    assert store.channel_ids("own") == {"UCmine"}
    assert store.videos(role="seed") == []
    assert [video.video_id for video in store.videos(role="own")] == ["v1"]


def _upload(
    store: Store, n: int, backend: str, *, views: int, age_days: float,
    model: str | None = "m", playbook: str | None = None,
    pipeline_fallback_reason: str | None = None,
) -> None:
    store.record_upload(
        thread_id=f"t{backend}{n}", render_id=f"r{n}", backend=backend, writer_model=model,
        writer_effort=None, playbook_version=playbook, writer_fallback_reason=None,
        pipeline_fallback_reason=pipeline_fallback_reason, title="t", description="d",
        hashtags=[], tags=[], now=NOW,
    )
    video_id = f"v{backend}{n}"
    store.link_upload(thread_id=f"t{backend}{n}", render_id=f"r{n}", video_id=video_id, now=NOW)
    store.upsert_video(
        VideoRecord(
            video_id=video_id, channel_id="UCmine", title="t", description="", tags=(),
            published_at=NOW - timedelta(days=age_days), duration_seconds=30, is_short=True,
            view_count=views, like_count=0, comment_count=0, fetched_at=NOW,
        )
    )


def test_report_groups_by_backend_and_warns_on_small_samples(tmp_path: Path) -> None:
    store = Store(tmp_path / "e.sqlite3")
    _upload(store, 1, "claude", views=1000, age_days=10)   # 100/day
    _upload(store, 2, "claude", views=3000, age_days=10)   # 300/day
    _upload(store, 3, "claude", views=99999, age_days=2)   # too young
    _upload(store, 4, "local", views=500, age_days=10)     # 50/day
    _upload(store, 5, "local_fallback", views=1500, age_days=10)  # 150/day
    store.record_upload(
        thread_id="unlinked", render_id="r", backend="local", writer_model="m", writer_effort=None,
        playbook_version=None, writer_fallback_reason=None, pipeline_fallback_reason=None,
        title="t", description="d", hashtags=[], tags=[], now=NOW,
    )

    result = report.build_report(store, now=NOW, derived_allowed=True)

    rows = {(row["backend"], row["model"]): row for row in result["by_backend_and_model"]}
    claude = rows[("claude", "m")]
    assert (claude["recorded"], claude["uploaded_and_linked"], claude["measurable_videos"]) == (3, 3, 2)
    assert claude["younger_than_7_days"] == 1
    assert claude["median_views_per_day"] == 200.0
    assert rows[("local", "m")]["recorded"] == 2
    assert result["comparison"]["local (incl. local_fallback)"] == {
        "measurable_videos": 2, "median_views_per_day": 100.0, "models": ["m"],
    }
    assert len(result["cautions"]) == 2
    assert all("not yet reliable" in caution for caution in result["cautions"])
    text = report.format_report(result)
    assert "median views/day" in text and "not yet reliable" in text


def test_report_drops_the_caution_at_twenty_per_group(tmp_path: Path) -> None:
    store = Store(tmp_path / "e.sqlite3")
    for n in range(20):
        _upload(store, n, "claude", views=1000, age_days=10)
        _upload(store, n, "local", views=1000, age_days=10)
    assert report.build_report(store, now=NOW, derived_allowed=True)["cautions"] == []


def test_report_hides_derived_metrics_until_compliance_is_accepted(tmp_path: Path) -> None:
    store = Store(tmp_path / "e.sqlite3")
    _upload(store, 1, "claude", views=1000, age_days=10)
    _upload(store, 2, "local", views=500, age_days=10)

    result = report.build_report(store, now=NOW)

    assert result["derived_metrics"] == "suppressed"
    assert result["comparison"] == {}
    assert result["cautions"] == [report.DERIVED_SUPPRESSED]
    rows = {row["backend"]: row for row in result["by_backend_and_model"]}
    assert rows["claude"]["recorded"] == 1
    assert rows["claude"]["median_views_per_day"] is None
    assert "YOUTUBE_DERIVED_METRICS_COMPLIANCE_ACCEPTED" in report.format_report(result)


def test_report_splits_each_backend_by_model_and_flags_a_mix(tmp_path: Path) -> None:
    store = Store(tmp_path / "e.sqlite3")
    _upload(store, 1, "claude", views=1000, age_days=10, model="claude-sonnet-5-5", playbook="pb1")
    _upload(store, 2, "claude", views=3000, age_days=10, model="claude-sonnet-5-5", playbook="pb2")
    _upload(store, 3, "local", views=500, age_days=10, model="qwen3:8b")
    _upload(store, 4, "local", views=900, age_days=10, model="gemma3:4b")
    _upload(store, 5, "local_fallback", views=700, age_days=10, model=None)

    result = report.build_report(store, now=NOW, derived_allowed=True)

    keys = [(row["backend"], row["model"]) for row in result["by_backend_and_model"]]
    assert keys == [
        ("claude", "claude-sonnet-5-5"),
        ("local", "gemma3:4b"),
        ("local", "qwen3:8b"),
        ("local_fallback", "unknown"),
    ]
    medians = {key: row["median_views_per_day"] for key, row in zip(keys, result["by_backend_and_model"])}
    assert medians[("local", "qwen3:8b")] == 50.0
    assert medians[("local", "gemma3:4b")] == 90.0
    local = result["comparison"]["local (incl. local_fallback)"]
    assert local["models"] == ["gemma3:4b", "qwen3:8b", "unknown"]
    mixed = [caution for caution in result["cautions"] if "mixes" in caution]
    assert len(mixed) == 2
    assert any("local (incl. local_fallback) mixes models" in caution for caution in mixed)
    assert any("claude mixes playbook versions (pb1, pb2)" in caution for caution in mixed)
    text = report.format_report(result)
    assert "qwen3:8b" in text and "models: gemma3:4b, qwen3:8b, unknown" in text


def test_report_leaves_out_drafts_the_optimizer_replaced(tmp_path: Path) -> None:
    # The deterministic fallback shipped, not the backend's draft, so counting
    # it would credit the fallback's views to whichever backend was asked.
    store = Store(tmp_path / "e.sqlite3")
    _upload(store, 1, "local", views=500, age_days=10)  # 50/day
    _upload(
        store, 2, "local", views=100, age_days=10, pipeline_fallback_reason="ungrounded"
    )
    _upload(
        store, 3, "claude", views=9000, age_days=10,
        pipeline_fallback_reason="platform_rule_failed",
    )

    result = report.build_report(store, now=NOW, derived_allowed=True)

    rows = {(row["backend"], row["model"]): row for row in result["by_backend_and_model"]}
    local = rows[("local", "m")]
    assert (local["recorded"], local["measurable_videos"]) == (2, 1)
    assert local["replaced_by_fallback"] == 1
    assert local["median_views_per_day"] == 50.0
    assert rows[("claude", "m")]["measurable_videos"] == 0
    assert result["comparison"]["claude"]["median_views_per_day"] is None
    assert "deterministic fallback" in result["method"]


def test_report_shows_an_unused_backend_as_a_zero_row(tmp_path: Path) -> None:
    store = Store(tmp_path / "e.sqlite3")
    _upload(store, 1, "local", views=500, age_days=10)
    rows = report.build_report(store, now=NOW, derived_allowed=True)["by_backend_and_model"]
    assert [(row["backend"], row["model"], row["recorded"]) for row in rows] == [
        ("claude", "-", 0), ("local", "m", 1), ("local_fallback", "-", 0),
    ]


# 4. smoke-test ------------------------------------------------------------------------


GOOD_JSON = json.dumps({
    "title": "Alcaraz return winner 🔥",
    "description": "Alcaraz rips the return.\nFrom inside the baseline.",
    "hashtags": ["#tennis", "#Alcaraz", "#shorts"],
    "tags": ["alcaraz", "return winner"],
})


def _cli_setup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.chdir(tmp_path)
    settings = _settings(tmp_path)
    monkeypatch.setattr(cli, "_pipeline_settings", lambda: settings)
    return settings.metadata_engine_config_path


def test_smoke_test_refuses_without_live(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture, adapter
) -> None:
    config_path = _cli_setup(monkeypatch, tmp_path)
    fake = adapter()
    assert cli.main(["--config", str(config_path), "smoke-test"]) == 2
    assert "--live" in caplog.text
    assert fake.calls == []
    assert Store(tmp_path / "engine.sqlite3").last_smoke_test_at() is None


def test_smoke_test_live_reports_usage_and_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], adapter
) -> None:
    config_path = _cli_setup(monkeypatch, tmp_path)
    fake = adapter(_result(GOOD_JSON), _result(GOOD_JSON, cache_read=900, cache_write=0))

    assert cli.main(["--config", str(config_path), "smoke-test", "--live"]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["playbook_is_sample"] is True
    assert first["validation"] == {"passed": True, "errors": []}
    assert first["returned_json"] == [GOOD_JSON]
    assert first["cached_input_tokens"] == 0
    assert "Run again within 5 minutes" in first["cache"]
    assert first["usage_per_call"][0]["cache_creation_input_tokens"] == 900
    assert first["cost_usd_from_spend_ledger"] == pytest.approx(0.0042)

    assert cli.main(["--config", str(config_path), "smoke-test", "--live"]) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["cached_input_tokens"] == 900
    assert second["cache"].startswith("Prompt cache hit")
    # Both requests carried the identical cached system prompt, and both are
    # labelled as smoke tests in the pipeline's spend ledger.
    assert fake.calls[0]["system"] == fake.calls[1]["system"]
    assert fake.calls[0]["cache_system"] is True
    assert "Sample playbook" in fake.calls[0]["system"]
    assert [call["purpose"] for call in fake.calls] == ["metadata_smoke_test"] * 2


def test_smoke_test_says_when_caching_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], adapter
) -> None:
    config_path = _cli_setup(monkeypatch, tmp_path)
    adapter(_result(GOOD_JSON), _result(GOOD_JSON))
    cli.main(["--config", str(config_path), "smoke-test", "--live"])
    capsys.readouterr()
    cli.main(["--config", str(config_path), "smoke-test", "--live"])
    assert "not working" in json.loads(capsys.readouterr().out)["cache"]


@pytest.mark.parametrize(
    "argv",
    [
        ["smoke-test", "--dry-run"],
        ["report", "--no-link"],
        ["report", "--json", "--no-link"],
        ["analyze", "--dry-run"],
    ],
)
def test_new_commands_dry_run_cleanly(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, argv: list[str]) -> None:
    config_path = _cli_setup(monkeypatch, tmp_path)
    assert cli.main(["--config", str(config_path), *argv]) == 0


def test_playbook_version_matches_history_copy(tmp_path: Path) -> None:
    config = _config(tmp_path)
    history = config.storage.playbook_dir / "history"
    history.mkdir(parents=True)
    (history / "playbook-20261001T000000Z.md").write_text("old")
    (history / "playbook-20261008T000000Z.md").write_text("current")
    assert engine_writer.playbook_version(config, "current") == "playbook-20261008T000000Z.md"
    assert engine_writer.playbook_version(config, "edited by hand") is None
