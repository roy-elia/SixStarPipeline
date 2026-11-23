"""Vision replay: collection, isolation and summary. No network, no Claude."""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict
from pathlib import Path

import pytest
from pydantic import ValidationError

from config import Settings
from models import SourceVisualAssessment
from replay_vision import (
    ReplayOutcome,
    collect_items,
    compare_fields,
    error_detail,
    main,
    replay,
    replay_settings,
    summarise,
)


def _state(url: str, decision: str, published: bool) -> dict:
    return {
        "approval_status": decision,
        "published_urls": ["https://youtube.com/shorts/x"] if published else [],
        "scouted_videos": [
            {
                "platform": "youtube_shorts",
                "origin_account": "example_creator_i",
                "video_url": url,
                "view_count": 1,
                "comment_count": 1,
                "save_count": 1,
                "audio_id": "a",
                "raw_transcript": "Alcaraz rally",
                "media_analysis": {
                    "duration_seconds": 30.0,
                    "width": 1080,
                    "height": 1920,
                    "fps": 30.0,
                    "bitrate_bps": 4_000_000,
                    "has_audio": True,
                    "technical_quality_score": 80,
                    "mean_motion_score": 0.2,
                    "peak_motion_score": 0.6,
                    "recommended_start_time": 0.0,
                    "recommended_end_time": 29.0,
                    "visual_assessment": {
                        "tennis_court_visible": True,
                        "active_point_visible": True,
                        "multiple_players_visible": True,
                        "shot_exchange_visible": True,
                        "point_payoff_visible": True,
                        "coherent_single_moment": True,
                        "scoreboard_or_match_context_visible": True,
                        "content_type": "live_match",
                        "action_score": 8,
                        "vertical_fit_score": 8,
                        "viral_moment_score": 8,
                        "video_quality_score": 8,
                        "large_obstructive_text": False,
                        "persistent_decorative_text": False,
                        "ranking_or_list_format": False,
                        "foreign_watermark_visible": False,
                        "summary": "A rally.",
                    },
                },
            }
        ],
    }


def _write(audit: Path, thread: str, state: dict) -> None:
    (audit / thread).mkdir(parents=True)
    (audit / thread / "latest_state.json").write_text(json.dumps(state))


def test_collects_recent_audited_verdicts_and_skips_test_threads(tmp_path) -> None:
    audit = tmp_path / "audit"
    _write(audit, "local", _state("https://example.com/local", "approved", False))
    _write(audit, "t1", _state("https://example.com/a", "approved", False))
    _write(audit, "t2", _state("https://example.com/b", "rejected", False))
    _write(audit, "t3", _state("https://example.com/a", "pending", True))
    items = collect_items(audit, limit=30)
    urls = sorted(str(item.source.video_url) for item in items)
    assert "https://example.com/local" not in urls
    assert len(urls) == len(set(urls)) == 2


def test_replay_settings_keep_every_cache_in_scratch(tmp_path) -> None:
    scratch = tmp_path / "scratch"
    settings = replay_settings(
        Settings(_env_file=None), scratch, tmp_path / "ledger.sqlite"
    )
    assert settings.source_vision_provider == "anthropic"
    assert settings.source_analysis_cache_enabled is False
    for path in (
        settings.source_cache_dir,
        settings.source_preview_cache_dir,
        settings.source_analysis_cache_dir,
    ):
        assert scratch in path.parents


def test_plan_only_spends_and_writes_nothing(tmp_path, capsys) -> None:
    audit = tmp_path / "audit"
    _write(audit, "t1", _state("https://example.com/a", "approved", False))
    ledger = tmp_path / "ledger.sqlite"
    assert main(["--audit-dir", str(audit), "--spend-ledger", str(ledger)]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["plan_only"] is True and plan["items"] == 1
    assert not ledger.exists()


def test_summary_counts_good_clips_each_gate_rejected() -> None:
    def outcome(good, ollama, claude, status="assessed"):
        return ReplayOutcome("t", "u", "approved", good, ollama, None, claude, None, status)

    summary = summarise(
        [
            outcome(True, True, True),
            outcome(True, True, False),
            outcome(False, False, False),
            outcome(True, True, False, "refused"),
            outcome(True, True, None, "unavailable:api_budget_exhausted"),
        ],
        {"charged_usd": "0.0100"},
    )
    assert summary["agreement"] == "2/4"
    assert summary["good_clips_rejected_by_claude"] == 2
    assert summary["good_clips_rejected_by_ollama"] == 0
    assert summary["refusals"] == 1
    assert summary["not_assessed"] == ["unavailable:api_budget_exhausted"]


def _assessment(**overrides) -> dict:
    payload = _state("https://example.com/a", "approved", False)
    analysis = payload["scouted_videos"][0]["media_analysis"]
    return {**analysis["visual_assessment"], **overrides}


def test_validation_error_detail_names_the_field_and_keeps_bounded_input() -> None:
    with pytest.raises(ValidationError) as caught:
        SourceVisualAssessment.model_validate(_assessment(summary="x" * 900))
    detail = error_detail(caught.value)
    assert detail[0]["loc"] == ["summary"]
    assert detail[0]["type"] == "string_too_long"
    assert detail[0]["input_length"] == 900
    assert len(detail[0]["input"]) == 600
    assert error_detail(RuntimeError("boom")) == "RuntimeError: boom"


def test_replay_keeps_both_assessments_raw_replies_and_errors(
    tmp_path, monkeypatch
) -> None:
    from services.downloader import SourceDownloadService
    from services.media_analysis import SourceMediaAnalysisService

    audit = tmp_path / "audit"
    _write(audit, "t1", _state("https://example.com/a", "approved", False))
    _write(audit, "t2", _state("https://example.com/b", "approved", False))
    items = collect_items(audit, limit=30)
    claude = _assessment(vertical_fit_score=3, summary="Tight crop.")

    async def download(self, source):
        return tmp_path / "source.mp4"

    async def request(self, model, **kwargs):
        if "example.com/b" in kwargs["prompt"]:
            return model.model_validate(_assessment(summary="y" * 700))
        return model.model_validate(claude)

    async def assess(self, *, path, source, start_time, end_time):
        # Stands in for the real pass: one main request, then a confirmation
        # whose failure the service swallows.
        assessment = await self._request_structured_vision(
            SourceVisualAssessment,
            prompt=str(source.video_url),
            images=[],
            num_predict=1,
            response_label="vision",
        )
        try:
            await self._request_structured_vision(
                SourceVisualAssessment,
                prompt="example.com/b",
                images=[],
                num_predict=1,
                response_label="payoff",
            )
        except ValidationError:
            pass
        return assessment

    monkeypatch.setattr(SourceDownloadService, "download_to_cache", download)
    monkeypatch.setattr(SourceMediaAnalysisService, "_request_structured_vision", request)
    monkeypatch.setattr(SourceMediaAnalysisService, "_assess_with_local_vision", assess)
    settings = replay_settings(
        Settings(_env_file=None, source_analysis_min_score=0),
        tmp_path / "scratch",
        tmp_path / "ledger.sqlite",
    )
    outcomes = {
        item.video_url: item for item in asyncio.run(replay(items, settings))
    }

    passed = outcomes["https://example.com/a"]
    assert passed.ollama_assessment["vertical_fit_score"] == 8
    assert passed.claude_assessment["vertical_fit_score"] == 3
    assert passed.claude_reason == (
        "local vision found unsafe zoomed or distorted vertical framing"
    )
    assert passed.claude_quality_score < passed.ollama_quality_score
    assert [call["label"] for call in passed.claude_calls] == ["vision", "payoff"]
    assert passed.claude_calls[0]["response"]["summary"] == "Tight crop."
    assert passed.claude_calls[1]["error"][0]["loc"] == ["summary"]
    assert "visual_assessment" not in passed.stored_analysis

    failed = outcomes["https://example.com/b"]
    assert failed.claude_status == "error:ValidationError"
    assert failed.claude_passed is None and failed.claude_assessment is None
    assert failed.error_detail[0]["type"] == "string_too_long"


def test_rescore_rejudges_saved_assessments_without_requests(tmp_path, capsys) -> None:
    payload = _state("https://example.com/a", "approved", False)
    analysis = dict(payload["scouted_videos"][0]["media_analysis"])
    ollama = analysis.pop("visual_assessment")
    saved = ReplayOutcome(
        "t1",
        "https://example.com/a",
        "approved",
        True,
        True,
        None,
        False,
        "stale reason",
        "assessed",
        ollama_assessment=ollama,
        claude_assessment=_assessment(action_score=7),
        stored_analysis=analysis,
    )
    path = tmp_path / "out.json"
    path.write_text(json.dumps([asdict(saved)]))
    rescored = tmp_path / "rescored.json"

    assert main(["--rescore", str(path), "--output", str(rescored)]) == 0

    report = json.loads(capsys.readouterr().out)
    assert report["good_clips_rejected_by_claude"] == 0
    item = json.loads(rescored.read_text())[0]
    assert item["claude_passed"] is True and item["claude_reason"] is None
    assert item["claude_quality_score"] < item["ollama_quality_score"]


def test_field_comparison_shows_where_the_providers_differ() -> None:
    def outcome(ollama: dict, claude: dict | None) -> ReplayOutcome:
        return ReplayOutcome(
            "t", "u", "approved", True, True, None, None, None, "assessed",
            ollama_quality_score=80.0,
            claude_quality_score=60.0 if claude else None,
            ollama_assessment=ollama,
            claude_assessment=claude,
        )

    fields = compare_fields(
        [
            outcome(_assessment(), _assessment(action_score=4, point_payoff_visible=False)),
            outcome(_assessment(), _assessment(action_score=6)),
            outcome(_assessment(), None),
        ]
    )
    assert fields["paired"] == 2
    assert fields["scores"]["action_score"] == {"ollama_mean": 8.0, "claude_mean": 5.0}
    assert fields["flags"]["point_payoff_visible"] == {"ollama_true": 2, "claude_true": 1}
    assert fields["quality_score"] == {"ollama_mean": 80.0, "claude_mean": 60.0}


def _claude_result(parsed: dict):
    from decimal import Decimal

    from services import anthropic_llm

    return anthropic_llm.ClaudeResult(
        parsed=parsed,
        text="",
        model="claude-haiku-5-5",
        stop_reason="end_turn",
        cost_usd=Decimal("0"),
        input_tokens=1,
        output_tokens=1,
        cache_creation_input_tokens=0,
        cache_read_input_tokens=0,
    )


def _replay_with_claude(tmp_path, monkeypatch, items, reply_for, **settings_updates):
    """Run replay() with the real service request path and a faked Claude call."""

    from services import anthropic_llm
    from services.downloader import SourceDownloadService
    from services.media_analysis import (
        FramingConfirmation,
        SourceMediaAnalysisService,
    )

    async def download(self, source):
        return tmp_path / "source.mp4"

    async def fake_call(**kwargs):
        return _claude_result(reply_for(kwargs["purpose"]))

    async def assess(self, *, path, source, start_time, end_time):
        # The main request, then a framing confirmation the service swallows.
        assessment = await self._request_structured_vision(
            SourceVisualAssessment,
            prompt="Assess.",
            images=[],
            num_predict=1,
            response_label="vision",
        )
        try:
            await self._request_structured_vision(
                FramingConfirmation,
                prompt="Frame.",
                images=[],
                num_predict=1,
                response_label="framing",
            )
        except ValidationError as exc:
            self._note_confirmation_failure("framing", exc)
        return assessment

    monkeypatch.setattr(SourceDownloadService, "download_to_cache", download)
    monkeypatch.setattr(SourceMediaAnalysisService, "_assess_with_local_vision", assess)
    monkeypatch.setattr(anthropic_llm, "call_claude_structured", fake_call)
    settings = replay_settings(
        Settings(_env_file=None, source_analysis_min_score=0, **settings_updates),
        tmp_path / "scratch",
        tmp_path / "ledger.sqlite",
    )
    outcomes = asyncio.run(replay(items, settings))
    return outcomes, anthropic_llm


_BAD_FRAMING = {
    "natural_proportions": False,
    "safe_with_contain_letterboxing": True,
    "tight_crop_zoom_or_distortion": False,
    # Assembled at run time so the tracked-file key scan does not match it.
    "evidence_text": "Leaked " + "sk-" + "ant-api03-abcdefghijklmnop in a frame.",
}


def test_failed_replies_are_kept_whole_and_redacted(tmp_path, monkeypatch) -> None:
    audit = tmp_path / "audit"
    _write(audit, "t1", _state("https://example.com/a", "approved", False))
    items = collect_items(audit, limit=30)

    def reply_for(purpose: str) -> dict:
        if purpose == "vision:vision":
            return _assessment(action_score=11, summary="Out of range.")
        return _BAD_FRAMING

    outcomes, anthropic_llm = _replay_with_claude(tmp_path, monkeypatch, items, reply_for)
    outcome = outcomes[0]

    assert outcome.claude_status == "error:ValidationError"
    assert outcome.error_detail[0]["loc"] == ["action_score"]
    # The whole reply, not only the failing field.
    assert outcome.error_reply["action_score"] == 11
    assert outcome.error_reply["summary"] == "Out of range."
    assert outcome.claude_calls[0]["reply"] == outcome.error_reply
    # The replay restores the module's call when it ends.
    assert anthropic_llm.call_claude_structured.__name__ == "fake_call"


def test_swallowed_framing_failure_is_in_the_output_with_its_reply(
    tmp_path, monkeypatch
) -> None:
    audit = tmp_path / "audit"
    _write(audit, "t1", _state("https://example.com/a", "approved", False))
    items = collect_items(audit, limit=30)

    def reply_for(purpose: str) -> dict:
        return _assessment() if purpose == "vision:vision" else _BAD_FRAMING

    outcomes, _ = _replay_with_claude(tmp_path, monkeypatch, items, reply_for)
    outcome = outcomes[0]

    # Pass/fail is decided without the failed confirmation, as before.
    assert outcome.claude_status == "assessed" and outcome.claude_passed is True
    assert outcome.confirmation_failures == [
        "framing confirmation failed validation (value_error)"
    ]
    framing = outcome.claude_calls[1]
    assert framing["label"] == "framing"
    assert framing["error"][0]["type"] == "value_error"
    assert framing["reply"]["natural_proportions"] is False
    assert "ant-api03" not in json.dumps(framing["reply"])
    assert "[redacted-anthropic-key]" in framing["reply"]["evidence_text"]
    assert summarise(outcomes, {})["confirmation_failures"] == {
        "framing confirmation failed validation (value_error)": 1
    }


def _negatives_file(tmp_path) -> Path:
    path = tmp_path / "negatives.json"
    source = _state("https://example.com/neg", "pending", False)["scouted_videos"][0]
    source = {key: value for key, value in source.items() if key != "media_analysis"}
    # As model_dump(mode="json") writes it: computed fields included.
    source.update(engagement_score=3, weighted_engagement_rate=0.1)
    path.write_text(
        json.dumps(
            [
                {
                    "kind": "ollama_rejected",
                    "ollama_reason": "local vision did not confirm a point conclusion or reaction",
                    "rejected_at": "2026-10-10T00:00:00+00:00",
                    "source": source,
                }
            ]
        )
    )
    return path


def test_negative_controls_get_a_window_without_vision_and_count_separately(
    tmp_path, monkeypatch
) -> None:
    from replay_vision import load_negatives
    from services.media_analysis import SourceMediaAnalysisService

    items = load_negatives(_negatives_file(tmp_path))
    probed: list[bool] = []
    window = json.loads(json.dumps(_state("u", "x", False)))["scouted_videos"][0][
        "media_analysis"
    ]
    window.pop("visual_assessment")

    async def analyze_file(self, path, source, **_kwargs):
        probed.append(self.settings.source_vision_enabled)
        from models import SourceMediaAnalysis

        return SourceMediaAnalysis.model_validate(window)

    monkeypatch.setattr(SourceMediaAnalysisService, "analyze_file", analyze_file)
    outcomes, _ = _replay_with_claude(
        tmp_path, monkeypatch, items, lambda purpose: _assessment()
    )
    outcome = outcomes[0]

    assert probed == [False]
    assert outcome.kind == "ollama_rejected" and outcome.good_clip is False
    assert outcome.ollama_passed is False
    assert outcome.ollama_reason == (
        "local vision did not confirm a point conclusion or reaction"
    )
    assert outcome.ollama_assessment is None
    assert outcome.stored_analysis["recommended_end_time"] == 29.0
    summary = summarise(outcomes, {})
    assert summary["negatives"] == 1
    assert summary["negatives_accepted_by_claude"] == 1


def test_plan_reports_a_true_ceiling_and_the_negatives(tmp_path, capsys) -> None:
    from replay_vision import REQUESTS_PER_ITEM, item_ceiling_usd

    audit = tmp_path / "audit"
    _write(audit, "t1", _state("https://example.com/a", "approved", False))
    args = ["--audit-dir", str(audit), "--negatives", str(_negatives_file(tmp_path))]
    assert main(args) == 0
    plan = json.loads(capsys.readouterr().out)

    assert plan["items"] == 2 and plan["negatives"] == 1
    assert len(plan["requests_per_item"]) == len(REQUESTS_PER_ITEM) == 6
    per_item = item_ceiling_usd(Settings())
    assert plan["per_item_ceiling_usd"] == format(per_item, "f")
    assert plan["worst_case_usd"] == format(per_item * 2, "f")


def test_more_frames_raise_the_ceiling(monkeypatch) -> None:
    from decimal import Decimal

    from replay_vision import item_ceiling_usd, request_plan

    four = Settings(_env_file=None)
    eight = Settings(_env_file=None, anthropic_vision_frame_count=8)
    assert [images for _, images in request_plan(four)] == [1, 1, 2, 1, 1, 1]
    assert [images for _, images in request_plan(eight)] == [2, 2, 2, 2, 2, 2]
    assert item_ceiling_usd(eight) > item_ceiling_usd(four) > Decimal("0")
