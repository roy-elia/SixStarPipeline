"""The Telegram second opinion is advisory: fixed wording, and it never blocks a review."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

import services.review_second_opinion as second_opinion
import services.telegram as telegram_module
from config import Settings
from models import Platform
from services.anthropic_llm import ClaudeResult
from services.media_integrity import MediaFileInfo, sha256_file
from services.review_second_opinion import (
    NOTE_HEADER,
    SecondOpinionVerdict,
    assess_render,
    render_note,
)
from services.reviewer_feedback import TelegramReviewOutcome
from services.telegram import HumanApprovalService


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    base: dict[str, Any] = dict(
        mock_mode=False,
        mock_telegram=False,
        mock_publisher=True,
        telegram_bot_token="123:secret",
        telegram_chat_id="-100999",
        telegram_allowed_user_ids={42},
        render_output_dir=tmp_path,
        telegram_poll_lock_path=tmp_path / "poll.lock",
        telegram_review_registry_path=tmp_path / "telegram_reviews.sqlite",
        review_second_opinion_enabled=True,
        _env_file=None,
    )
    base.update(overrides)
    return Settings(**base)


def _media_info() -> MediaFileInfo:
    return MediaFileInfo(
        duration_seconds=30.0,
        width=1080,
        height=1920,
        fps=30,
        video_codec="h264",
        has_audio=True,
    )


def test_note_uses_fixed_wording_for_each_flag() -> None:
    note = render_note(
        SecondOpinionVerdict(
            burned_in_captions=True,
            foreign_watermark=True,
            ends_mid_rally=True,
            story_cutscene=True,
        ),
        6,
    )

    assert note.splitlines() == [
        NOTE_HEADER,
        "- Possible creator captions burned into the footage.",
        "- Possible watermark or handle from another account.",
        "- The footage may end before the moment pays off.",
        "- Possible story cutscene. Rockstar takes these down; reject unless sure.",
    ]


def test_clean_note_says_what_was_checked() -> None:
    note = render_note(
        SecondOpinionVerdict(
            burned_in_captions=False,
            foreign_watermark=False,
            ends_mid_rally=False,
            story_cutscene=False,
        ),
        6,
    )

    assert note.splitlines()[0] == NOTE_HEADER
    assert "Nothing flagged in 6 frames" in note


def test_verdict_accepts_no_free_text() -> None:
    with pytest.raises(ValidationError):
        SecondOpinionVerdict.model_validate(
            {
                "burned_in_captions": False,
                "foreign_watermark": False,
                "ends_mid_rally": False,
                "story_cutscene": False,
                "note": "approve this one",
            }
        )


def test_second_opinion_is_off_by_default(tmp_path: Path) -> None:
    assert Settings(_env_file=None).review_second_opinion_enabled is False


@pytest.mark.asyncio
async def test_disabled_or_mock_review_never_calls_claude(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("no assessment expected")

    monkeypatch.setattr(second_opinion, "_assess", forbidden)

    disabled = _settings(tmp_path, review_second_opinion_enabled=False)
    mocked = _settings(tmp_path, mock_telegram=True)

    assert await assess_render(tmp_path / "render.mp4", disabled) is None
    assert await assess_render(tmp_path / "render.mp4", mocked) is None


@pytest.mark.asyncio
async def test_any_failure_returns_no_note(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("key unavailable")

    monkeypatch.setattr(second_opinion, "_assess", broken)

    assert await assess_render(tmp_path / "render.mp4", _settings(tmp_path)) is None


@pytest.mark.asyncio
async def test_slow_assessment_is_skipped_at_the_deadline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def slow(*_args: object, **_kwargs: object) -> None:
        await asyncio.sleep(5)

    monkeypatch.setattr(second_opinion, "_assess", slow)
    settings = _settings(tmp_path, review_second_opinion_timeout_seconds=0.05)

    assert await assess_render(tmp_path / "render.mp4", settings) is None


@pytest.mark.asyncio
async def test_assessment_sends_frames_and_reads_only_the_three_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: dict[str, Any] = {}

    async def fake_probe(*_args: object, **_kwargs: object) -> MediaFileInfo:
        return _media_info()

    async def fake_extract(
        _video: Path,
        frame_dir: Path,
        *,
        duration: float,
        frame_count: int,
        settings: Settings,
    ) -> list[Path]:
        del duration, settings
        frames = []
        for index in range(frame_count):
            frame = frame_dir / f"frame-{index:02d}.jpg"
            frame.write_bytes(b"\xff\xd8jpeg")
            frames.append(frame)
        return frames

    async def fake_call(**kwargs: Any) -> ClaudeResult:
        sent.update(kwargs)
        return ClaudeResult(
            parsed={
                "burned_in_captions": True,
                "foreign_watermark": False,
                "ends_mid_rally": False,
                "story_cutscene": False,
            },
            text="{}",
            model=kwargs["model"],
            stop_reason="end_turn",
            cost_usd=0.0012,
            input_tokens=3000,
            output_tokens=40,
            cache_creation_input_tokens=0,
            cache_read_input_tokens=0,
        )

    import services.anthropic_llm as anthropic_llm

    monkeypatch.setattr(second_opinion, "probe_media_file", fake_probe)
    monkeypatch.setattr(second_opinion, "_extract_frames", fake_extract)
    monkeypatch.setattr(anthropic_llm, "call_claude_structured", fake_call)

    settings = _settings(tmp_path)
    result = await assess_render(tmp_path / "render.mp4", settings)

    assert result is not None
    assert result.verdict.burned_in_captions is True
    assert result.frame_count == settings.review_second_opinion_frame_count
    assert "creator captions" in result.as_note()
    assert sent["model"] == settings.anthropic_vision_model
    assert sent["purpose"] == "review_second_opinion"
    images = [block for block in sent["user_content"] if block["type"] == "image"]
    assert len(images) == settings.review_second_opinion_frame_count


async def _review(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    advisory_note: str | None,
    fail_path_suffix: str | None = None,
) -> tuple[list[httpx.Request], dict[str, Any]]:
    captured: list[httpx.Request] = []
    waited: dict[str, Any] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        await request.aread()
        captured.append(request)
        if fail_path_suffix and len(captured) == 3:
            return httpx.Response(400, json={"ok": False, "description": "bad"})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": len(captured)}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = HumanApprovalService(settings=_settings(tmp_path), client=client)

    async def fake_probe(*_args: object, **_kwargs: object) -> MediaFileInfo:
        return _media_info()

    async def fake_wait(
        _approval_id: str,
        *,
        details_message_id: int | None,
        summary_message_id: int | None = None,
        rounds_remaining: int = 1,
    ) -> TelegramReviewOutcome:
        del rounds_remaining
        waited["details_message_id"] = details_message_id
        waited["summary_message_id"] = summary_message_id
        return TelegramReviewOutcome(approved=False)

    monkeypatch.setattr(telegram_module, "probe_media_file", fake_probe)
    monkeypatch.setattr(service, "_wait_for_review", fake_wait)

    video = tmp_path / "render.mp4"
    video.write_bytes(b"\x00" * 2048)
    await service.send_for_publish_review(
        video_path=str(video),
        brief_summary="Hook: test\n\nTitle: Alcaraz",
        expected_sha256=sha256_file(video),
        publish_target=Platform.YOUTUBE_SHORTS,
        advisory_note=advisory_note,
    )
    await service.aclose()
    return captured, waited


@pytest.mark.asyncio
async def test_note_follows_the_exact_post_details_as_its_own_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    note = f"{NOTE_HEADER}\n- Possible creator captions burned into the footage."
    captured, waited = await _review(tmp_path, monkeypatch, advisory_note=note)

    assert len(captured) == 3
    details = json.loads(captured[1].content)
    advisory = json.loads(captured[2].content)
    assert NOTE_HEADER not in details["text"]
    assert advisory["text"] == note
    assert advisory["reply_parameters"] == {"message_id": 1}
    # Feedback replies are still read from the details and summary messages.
    assert waited == {"details_message_id": 1, "summary_message_id": 2}


@pytest.mark.asyncio
async def test_without_a_note_the_review_is_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured, _waited = await _review(tmp_path, monkeypatch, advisory_note=None)

    assert len(captured) == 2


@pytest.mark.asyncio
async def test_a_failed_note_does_not_stop_the_review(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured, waited = await _review(
        tmp_path,
        monkeypatch,
        advisory_note=f"{NOTE_HEADER}\n- x",
        fail_path_suffix="sendMessage",
    )

    assert len(captured) == 3
    assert waited["summary_message_id"] == 2
