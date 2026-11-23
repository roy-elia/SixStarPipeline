"""Writer, analyst and CLI tests. Claude is faked at the pipeline adapter.

``metadata_engine.claude.call_claude_structured`` is the only route to Claude,
so replacing it is enough to keep every test off the network and the Keychain.
One test runs the real adapter and spend ledger with a fake key and client.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr

from config import Settings
from metadata_engine import analyst, cli, stats
from metadata_engine import writer as writer_module
from metadata_engine import claude as engine_claude
from metadata_engine.claude import ClaudeCallFailed
from metadata_engine.settings import EngineConfig, StorageConfig
from metadata_engine.store import Store, VideoRecord
from metadata_engine.writer import (
    MetadataWriter,
    VideoContext,
    WrittenMetadata,
    validate,
    write_with_fallback,
)
from services.anthropic_errors import AnthropicCallFailed
from services.api_spend import ApiBudgetExhausted
from services.youtube_metadata_rules import youtube_rules

NOW = datetime(2026, 10, 15, 18, 0, tzinfo=UTC)


def result(payload: dict | str, *, cache_read: int = 0, cache_write: int = 900) -> SimpleNamespace:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return SimpleNamespace(
        parsed=json.loads(text),
        text=text,
        model="claude-sonnet-5-5",
        stop_reason="end_turn",
        cost_usd=Decimal("0.0123"),
        input_tokens=120,
        output_tokens=300,
        cache_creation_input_tokens=cache_write,
        cache_read_input_tokens=cache_read,
    )


class FakeAdapter:
    """Stands in for services.anthropic_llm.call_claude_structured."""

    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply


@pytest.fixture
def adapter(monkeypatch: pytest.MonkeyPatch):
    def install(*replies: Any) -> FakeAdapter:
        fake = FakeAdapter(*replies)
        monkeypatch.setattr(engine_claude, "call_claude_structured", fake)
        return fake

    return install


def _config(tmp_path: Path) -> EngineConfig:
    return EngineConfig(
        storage=StorageConfig(
            database=tmp_path / "engine.sqlite3", playbook_dir=tmp_path / "playbooks"
        )
    )


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "anthropic_spend_ledger_path": tmp_path / "api_spend.sqlite",
        # The engine's derived-metric gates are tested on their own.
        "youtube_derived_metrics_compliance_accepted": True,
        "_env_file": None,
        **overrides,
    }
    return Settings(**values)


GOOD = {
    "title": "Alcaraz return winner",
    "description": "Alcaraz steps in and rips the return.\nWatch the footwork.",
    "hashtags": ["#tennis", "#Alcaraz", "#shorts"],
    "tags": ["alcaraz", "tennis highlights", "return winner"],
}
CONTEXT = VideoContext(players=["alcaraz"], moment="return winner", notes="Alcaraz rips a return")


def _write(config: EngineConfig, settings: Settings, context: VideoContext = CONTEXT, **kw: Any):
    writer = MetadataWriter(config, settings, "# Playbook\nUse player first.", house_rules="- rule")
    return writer, asyncio.run(writer.write(context, **kw))


# Writer ---------------------------------------------------------------------


def test_writer_request_shape_and_cached_system_is_stable(tmp_path: Path, adapter) -> None:
    fake = adapter(result(GOOD), result(GOOD))
    config, settings = _config(tmp_path), _settings(tmp_path)
    writer = MetadataWriter(config, settings, "# Playbook\nUse player first.", house_rules="- rule")

    first = asyncio.run(writer.write(CONTEXT))
    second = asyncio.run(writer.write(VideoContext(players=["alcaraz"], moment="drop shot")))

    assert first.metadata == WrittenMetadata(**GOOD)
    assert second.metadata is not None
    call_a, call_b = fake.calls
    for call in (call_a, call_b):
        assert call["model"] == "claude-sonnet-5-5"
        assert call["effort"] == "medium"
        assert call["max_tokens"] >= 4000
        assert call["purpose"] == "metadata_writer"
        assert call["cache_system"] is True
        assert call["schema"]["required"] == ["title", "description", "hashtags", "tags"]
        assert "# Playbook" in call["system"]
    # Byte-identical system prompt between videos; per-video text is the user turn.
    assert call_a["system"] == call_b["system"]
    assert call_a["user_content"] != call_b["user_content"]
    assert first.calls[0]["cache_creation_input_tokens"] == 900
    assert first.calls[0]["cost_usd"] == pytest.approx(0.0123)


def test_writer_honours_the_pipeline_cache_switch(tmp_path: Path, adapter) -> None:
    fake = adapter(result(GOOD))
    _write(_config(tmp_path), _settings(tmp_path, anthropic_prompt_cache_enabled=False))
    assert fake.calls[0]["cache_system"] is False


def test_writer_retries_once_with_errors_then_succeeds(tmp_path: Path, adapter) -> None:
    fake = adapter(result(dict(GOOD, title="x" * 120)), result(GOOD))
    _, outcome = _write(_config(tmp_path), _settings(tmp_path))

    assert outcome.metadata is not None
    assert outcome.attempts == 2
    assert fake.calls[1]["purpose"] == "metadata_writer:retry"
    retry_text = fake.calls[1]["user_content"][0]["text"]
    assert "title is 120 characters" in retry_text


def test_writer_retries_after_non_json_then_falls_back(tmp_path: Path, adapter) -> None:
    adapter(
        AnthropicCallFailed("invalid_output", "response was not JSON", raw_output="oops"),
        result({"title": 1, "description": "", "hashtags": [], "tags": []}),
    )
    _, outcome = _write(_config(tmp_path), _settings(tmp_path))

    assert outcome.metadata is None
    assert outcome.fallback_reason == "invalid_output"
    assert outcome.attempts == 2


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (AnthropicCallFailed("refusal", category="cyber"), "refusal"),
        (AnthropicCallFailed("max_tokens"), "max_tokens"),
        (AnthropicCallFailed("key_unavailable", "no key store on Linux"), "key_unavailable"),
        (ApiBudgetExhausted("monthly", Decimal("0.10"), Decimal("0")), "budget_exhausted"),
    ],
)
def test_writer_failures_fall_back_without_retry(tmp_path: Path, adapter, error, reason) -> None:
    fake = adapter(error)
    _, outcome = _write(_config(tmp_path), _settings(tmp_path))

    assert outcome.metadata is None
    assert outcome.fallback_reason == reason
    assert len(fake.calls) == 1


def test_writer_extra_validator_feeds_the_retry(tmp_path: Path, adapter) -> None:
    fake = adapter(result(GOOD), result(GOOD))
    seen: list[str] = []

    def house(metadata: WrittenMetadata) -> list[str]:
        seen.append(metadata.title)
        return ["pipeline rule failed: youtube_title_emoji"] if len(seen) == 1 else []

    _, outcome = _write(_config(tmp_path), _settings(tmp_path), extra_validator=house)
    assert outcome.metadata is not None
    assert "youtube_title_emoji" in fake.calls[1]["user_content"][0]["text"]


def test_validate_rejects_invented_facts_and_limits() -> None:
    roster = ["alcaraz", "sinner", "djokovic"]
    invented = WrittenMetadata(
        title="Alcaraz beats Sinner 6-4 at 2025 final",
        description="<b>",
        hashtags=["#tennis", "#no space", "#tennis"],
        tags=["x" * 300, "y" * 300],
    )
    errors = " | ".join(validate(invented, CONTEXT, roster=roster, max_hashtags=2))
    assert "sinner" in errors
    assert "2025" in errors
    assert "6-4" in errors
    assert "< or >" in errors
    assert "at most 2" in errors
    assert "duplicate hashtags" in errors
    assert "tags total" in errors
    assert validate(WrittenMetadata(**GOOD), CONTEXT, roster=roster, max_hashtags=5) == []


def test_validate_counts_description_in_bytes() -> None:
    long = WrittenMetadata(title="t", description="é" * 2600, hashtags=[], tags=[])
    errors = validate(long, VideoContext(), roster=[], max_hashtags=5)
    assert any("5200 bytes" in error for error in errors)


def test_write_with_fallback_needs_a_playbook(tmp_path: Path, adapter) -> None:
    config, settings = _config(tmp_path), _settings(tmp_path)
    fake = adapter(result(GOOD))
    outcome = asyncio.run(write_with_fallback(config, CONTEXT, settings=settings))
    assert outcome.fallback_reason == "no_playbook"
    assert fake.calls == []

    config.playbook_path.parent.mkdir(parents=True)
    config.playbook_path.write_text("pb")
    assert asyncio.run(write_with_fallback(config, CONTEXT, settings=settings)).metadata is not None


def test_real_adapter_reserves_and_settles_engine_calls_in_the_shared_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No fake adapter here: the pipeline's own adapter and spend ledger run,
    with only the key store and the HTTP client replaced."""

    import services.anthropic_llm as anthropic_llm
    from services.api_spend import ledger_from_settings

    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(
        anthropic_llm, "read_api_key", lambda backend=None: SecretStr("sk-ant-" + "test-key-0000")
    )
    sent: list[dict] = []

    class FakeMessages:
        async def create(self, **params: Any) -> Any:
            sent.append(params)
            return SimpleNamespace(
                content=[SimpleNamespace(type="text", text=json.dumps(GOOD))],
                stop_reason="end_turn",
                usage=SimpleNamespace(
                    input_tokens=200, output_tokens=400,
                    cache_creation_input_tokens=0, cache_read_input_tokens=0,
                ),
            )

    class FakeClient:
        messages = FakeMessages()

        async def close(self) -> None:
            pass

    monkeypatch.setattr(engine_claude, "default_client_factory", lambda key, settings: FakeClient())
    settings = _settings(tmp_path)
    _, outcome = _write(_config(tmp_path), settings)

    assert outcome.metadata == WrittenMetadata(**GOOD)
    params = sent[0]
    assert not {"temperature", "top_p", "top_k", "tool_choice"} & set(params)
    assert params["messages"][-1]["role"] == "user"
    assert params["output_config"]["effort"] == "medium"
    assert params["system"][0]["cache_control"] == {"type": "ephemeral"}
    spent = Decimal(str(ledger_from_settings(settings).status().as_dict()["spent_usd"]))
    # 200 in at $2/M plus 400 out at $10/M.
    assert spent == Decimal("0.0044")


# Analyst --------------------------------------------------------------------


def _seed_videos(store: Store) -> None:
    def video(vid: str, channel: str, *, views: int, days: int, title: str) -> VideoRecord:
        return VideoRecord(
            video_id=vid, channel_id=channel, title=title,
            description="What a point\n#tennis #alcaraz", tags=("tennis",),
            published_at=NOW - timedelta(days=days), duration_seconds=40, is_short=True,
            view_count=views, like_count=1, comment_count=1, fetched_at=NOW,
        )

    rows = [
        video("a1", "UCbig", views=1_000_000, days=10, title="Alcaraz insane tweener winner at the net 🔥"),
        video("a2", "UCbig", views=500_000, days=10, title="Rally of the year"),
        video("a3", "UCbig", views=400_000, days=10, title="Big serve"),
        video("b1", "UCsmall", views=3_000, days=10, title="Sinner drop shot magic 😱"),
        video("b2", "UCsmall", views=1_000, days=10, title="Practice session"),
        video("b3", "UCsmall", views=1_000, days=10, title="Warm up"),
        video("young", "UCsmall", views=9_999_999, days=2, title="Too young"),
    ]
    for channel in ("UCbig", "UCsmall"):
        store.upsert_channel(
            channel_id=channel, seed=channel, title=channel, uploads_playlist_id="UU",
            subscriber_count=None, now=NOW,
        )
    for row in rows:
        store.upsert_video(row)


def test_stats_normalise_to_each_channel_median(tmp_path: Path) -> None:
    store = Store(tmp_path / "s.sqlite3")
    _seed_videos(store)
    scored = stats.score(
        store.videos(), min_age_days=7, min_videos_per_channel=3,
        shorts_only=True, players=["alcaraz", "sinner"], channel_titles={},
    )
    by_id = {item.video.video_id: item for item in scored}
    assert "young" not in by_id
    # Both channel tops sit at 2x and 3x their own medians despite a 300x size gap.
    assert by_id["a1"].relative == pytest.approx(2.0)
    assert by_id["b1"].relative == pytest.approx(3.0)
    assert by_id["a1"].features["title_names_player"] is True
    assert by_id["a1"].features["title_emoji_position"] == "end"
    summary = stats.summarize(scored, min_hashtag_uses=2)
    assert summary["videos"] == 6
    assert summary["boolean_features"]["title_names_player"]["n_with"] == 2


PLAYBOOK = (
    "# Tennis Shorts playbook\n\n## Applies under current rules\n### Title patterns\n"
    "- [Player] + [shot] (n=2).\n\n## Would need a rule change\nNone: data too thin."
)


def _analyze(config: EngineConfig, store: Store, tmp_path: Path):
    return asyncio.run(
        analyst.analyze(
            config, store, _settings(tmp_path), rules=youtube_rules(None), clock=lambda: NOW
        )
    )


def test_analyze_writes_playbook_and_dated_copy(tmp_path: Path, adapter) -> None:
    config = _config(tmp_path)
    store = Store(config.storage.database)
    _seed_videos(store)
    fake = adapter(result({"playbook_markdown": PLAYBOOK}))

    outcome = _analyze(config, store, tmp_path)

    call = fake.calls[0]
    assert call["model"] == "claude-opus-5-5"
    assert call["effort"] == "medium"
    assert call["max_tokens"] >= 16_000
    assert call["purpose"] == "metadata_analyst"
    assert call["schema"]["required"] == ["playbook_markdown"]
    assert outcome.staged_path == config.staged_playbook_path
    assert outcome.staged_path.read_text().endswith(PLAYBOOK + "\n")
    assert outcome.staged_sha256 == analyst.sha256_text(outcome.staged_path.read_text())
    assert outcome.dated_path.name == "playbook-20261015T180000Z.md"
    assert outcome.dated_path.read_text() == outcome.staged_path.read_text()
    assert outcome.cost_usd == pytest.approx(0.0123)
    # Competitor titles shaped it: nothing reaches the writer until approved.
    assert not config.playbook_path.exists()


def test_approving_the_staged_playbook_makes_it_live(tmp_path: Path, adapter) -> None:
    config = _config(tmp_path)
    store = Store(config.storage.database)
    _seed_videos(store)
    adapter(result({"playbook_markdown": PLAYBOOK}))
    outcome = _analyze(config, store, tmp_path)
    staged_text = outcome.staged_path.read_text()

    live = analyst.approve_playbook(config, _settings(tmp_path), sha256=outcome.staged_sha256)

    assert live == config.playbook_path
    assert live.read_text() == staged_text
    assert not config.staged_playbook_path.exists()
    # The writer's version lookup still finds the dated copy.
    assert writer_module.playbook_version(config, live.read_text()) == outcome.dated_path.name


def test_approval_refuses_a_staged_playbook_that_changed(tmp_path: Path, adapter) -> None:
    config = _config(tmp_path)
    store = Store(config.storage.database)
    _seed_videos(store)
    adapter(result({"playbook_markdown": PLAYBOOK}))
    outcome = _analyze(config, store, tmp_path)
    outcome.staged_path.write_text("# Something else\n")

    with pytest.raises(analyst.PlaybookApprovalError, match="does not match"):
        analyst.approve_playbook(config, _settings(tmp_path), sha256=outcome.staged_sha256)
    assert not config.playbook_path.exists()


def test_approval_refuses_without_derived_metric_compliance(tmp_path: Path, adapter) -> None:
    config = _config(tmp_path)
    store = Store(config.storage.database)
    _seed_videos(store)
    adapter(result({"playbook_markdown": PLAYBOOK}))
    outcome = _analyze(config, store, tmp_path)
    settings = _settings(tmp_path, youtube_derived_metrics_compliance_accepted=False)

    with pytest.raises(analyst.PlaybookApprovalError, match="COMPLIANCE_ACCEPTED"):
        analyst.approve_playbook(config, settings, sha256=outcome.staged_sha256)
    assert not config.playbook_path.exists()


def test_analyze_refuses_before_calling_without_compliance(tmp_path: Path, adapter) -> None:
    config = _config(tmp_path)
    store = Store(config.storage.database)
    _seed_videos(store)
    fake = adapter(result({"playbook_markdown": PLAYBOOK}))
    settings = _settings(tmp_path, youtube_derived_metrics_compliance_accepted=False)

    with pytest.raises(ClaudeCallFailed, match="derived_metrics_not_accepted"):
        asyncio.run(
            analyst.analyze(config, store, settings, rules=youtube_rules(None), clock=lambda: NOW)
        )
    assert fake.calls == []
    assert not config.staged_playbook_path.exists()


def test_writer_falls_back_without_compliance(tmp_path: Path, adapter) -> None:
    config = _config(tmp_path)
    config.playbook_path.parent.mkdir(parents=True, exist_ok=True)
    config.playbook_path.write_text(PLAYBOOK)
    fake = adapter(result(GOOD))
    settings = _settings(tmp_path, youtube_derived_metrics_compliance_accepted=False)

    outcome = asyncio.run(write_with_fallback(config, CONTEXT, settings=settings))

    assert outcome.metadata is None
    assert outcome.fallback_reason == "derived_metrics_not_accepted"
    assert fake.calls == []


def test_analyze_retries_when_playbook_copies_competitor_titles(tmp_path: Path, adapter) -> None:
    config = _config(tmp_path)
    store = Store(config.storage.database)
    _seed_videos(store)
    copied = PLAYBOOK + "\nUse titles like: Alcaraz insane tweener winner at the net"
    fake = adapter(result({"playbook_markdown": copied}), result({"playbook_markdown": copied}))

    with pytest.raises(ClaudeCallFailed, match="copied_text"):
        _analyze(config, store, tmp_path)
    assert "word for word" in fake.calls[1]["user_content"][0]["text"]
    assert fake.calls[1]["purpose"] == "metadata_analyst:retry"
    assert not config.playbook_path.exists()


def test_analyze_without_data_refuses_before_calling(tmp_path: Path, adapter) -> None:
    config = _config(tmp_path)
    fake = adapter()
    with pytest.raises(ClaudeCallFailed, match="no_data"):
        _analyze(config, Store(config.storage.database), tmp_path)
    assert fake.calls == []


# CLI ------------------------------------------------------------------------


@pytest.fixture
def cli_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    settings = _settings(tmp_path)
    monkeypatch.setattr(cli, "_pipeline_settings", lambda: settings)
    path = tmp_path / "sources.yaml"
    path.write_text(
        "channels: ['@example_creator_q']\n"
        f"storage:\n  database: {tmp_path / 'db.sqlite3'}\n  playbook_dir: {tmp_path / 'pb'}\n"
    )
    return path


@pytest.mark.parametrize(
    "argv",
    [
        ["collect", "--dry-run"],
        ["discover", "--dry-run"],
        ["analyze", "--dry-run"],
        ["write-metadata", "--dry-run", "--players", "Alcaraz", "--moment", "tweener"],
        ["stats"],
    ],
)
def test_cli_dry_runs_exit_cleanly_without_keys(
    cli_config: Path, argv: list[str], capsys: pytest.CaptureFixture[str], adapter
) -> None:
    fake = adapter()
    assert cli.main(["--config", str(cli_config), *argv]) == 0
    assert json.loads(capsys.readouterr().out)
    assert fake.calls == []


def test_cli_collect_needs_the_youtube_key(cli_config: Path) -> None:
    assert cli.main(["--config", str(cli_config), "collect"]) == 2
    assert cli.main(["--config", str(cli_config), "discover"]) == 1  # disabled by default


def test_cli_analyze_reports_a_claude_failure(
    cli_config: Path, tmp_path: Path, adapter, caplog: pytest.LogCaptureFixture
) -> None:
    store = Store(tmp_path / "db.sqlite3")
    _seed_videos(store)
    store.close()
    adapter(AnthropicCallFailed("key_unavailable", "Linux has no key store"))
    with caplog.at_level(logging.ERROR):
        assert cli.main(["--config", str(cli_config), "analyze"]) == 1
    assert "key_unavailable" in caplog.text
