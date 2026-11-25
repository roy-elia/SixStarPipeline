"""An advisory Claude look at a rendered clip, shown beside its Telegram review.

The reviewer still makes every decision. This module only produces a short,
fixed-wording note that points at the problems a reviewer most often rejects
for: creator captions burned into the footage, another account's watermark, and
an edit that stops before the point is over.

Nothing here can approve, reject, or delay a review. Every failure - no key, a
spend block, a refusal, a timeout, an unreadable render - returns ``None`` and
the review goes out exactly as it would have without this module. The note is
built from three booleans and fixed phrases, so no model-written text reaches
the chat, and it is never part of the digest-bound post details.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import tempfile
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from config import Settings
from services.media_integrity import probe_media_file
from services.subprocess_security import communicate_with_cleanup, spawn_process


logger = logging.getLogger(__name__)

FRAME_WIDTH = 432
FFMPEG_TIMEOUT_SECONDS = 60.0
NOTE_HEADER = "[SECOND OPINION] Advisory only. It never approves or rejects."

PROMPT = """These frames are taken in order from one vertical GTA 6 gameplay
Short, the last frame from its final second. The source footage sits in a band
in the middle of each frame. Anything in the bars above and below that band,
and any closing branded card, was added by us: ignore it. The game's own HUD,
minimap, wanted stars, menus and in-world signs are not captions.

Answer three questions about the source footage only:
- burned_in_captions: is creator text (subtitles, story captions, commentary
  text, emoji text) burned into the footage in any frame?
- foreign_watermark: is another account's handle, logo or watermark visible on
  the footage in any frame?
- ends_mid_rally: in the last footage frames, is the action still under way
  (a chase, fight, stunt or crash still unfolding) with no clear payoff,
  escape, landing or end of the moment?
- story_cutscene: does any frame show a story cutscene, a mission briefing or
  ending, or a non-playable cinematic, rather than free gameplay?

Answer false whenever you are not sure."""


class SecondOpinionVerdict(BaseModel):
    """The only fields the model returns. No free text crosses into the chat."""

    model_config = ConfigDict(extra="forbid")

    burned_in_captions: bool
    foreign_watermark: bool
    ends_mid_rally: bool
    # Rockstar takes down cutscene and story uploads; the caption filter only
    # sees words, so this looks at the frames.
    story_cutscene: bool


@dataclass(frozen=True)
class SecondOpinion:
    verdict: SecondOpinionVerdict
    frame_count: int
    cost_usd: float

    def as_note(self) -> str:
        return render_note(self.verdict, self.frame_count)


def render_note(verdict: SecondOpinionVerdict, frame_count: int) -> str:
    lines = [NOTE_HEADER]
    if verdict.burned_in_captions:
        lines.append("- Possible creator captions burned into the footage.")
    if verdict.foreign_watermark:
        lines.append("- Possible watermark or handle from another account.")
    if verdict.ends_mid_rally:
        lines.append("- The footage may end before the moment pays off.")
    if verdict.story_cutscene:
        lines.append("- Possible story cutscene. Rockstar takes these down; reject unless sure.")
    if len(lines) == 1:
        lines.append(
            f"- Nothing flagged in {frame_count} frames "
            "(captions, watermark, mid-action ending, cutscene)."
        )
    return "\n".join(lines)


async def assess_render(
    video_path: str | Path,
    settings: Settings,
) -> SecondOpinion | None:
    """Return Claude's advisory flags for a render, or ``None`` on any failure."""

    if not settings.review_second_opinion_enabled or settings.use_mock_telegram:
        # A mock review never reaches a person, so a note would be spend for
        # nobody.
        return None
    try:
        return await asyncio.wait_for(
            _assess(Path(video_path), settings),
            timeout=settings.review_second_opinion_timeout_seconds,
        )
    except Exception as exc:  # noqa: BLE001 - advisory only; the review must still go out
        logger.warning("review second opinion skipped: %s", type(exc).__name__)
        return None


async def _assess(video: Path, settings: Settings) -> SecondOpinion:
    # Imported here so a deployment without the Anthropic SDK never loads it.
    from services.anthropic_llm import call_claude_structured

    info = await probe_media_file(video, settings)
    frame_count = settings.review_second_opinion_frame_count
    with tempfile.TemporaryDirectory(prefix="second-opinion-") as raw_dir:
        frame_dir = Path(raw_dir)
        frames = await _extract_frames(
            video,
            frame_dir,
            duration=info.duration_seconds,
            frame_count=frame_count,
            settings=settings,
        )
        content: list[dict[str, object]] = [
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": "image/jpeg",
                    "data": base64.b64encode(frame.read_bytes()).decode("ascii"),
                },
            }
            for frame in frames
        ]
    content.append({"type": "text", "text": PROMPT})
    result = await call_claude_structured(
        settings=settings,
        model=settings.anthropic_vision_model,
        effort="low",
        max_tokens=settings.anthropic_vision_max_tokens,
        system=None,
        user_content=content,
        schema=SecondOpinionVerdict,
        purpose="review_second_opinion",
    )
    verdict = SecondOpinionVerdict.model_validate(result.parsed)
    return SecondOpinion(
        verdict=verdict,
        frame_count=len(frames),
        cost_usd=float(result.cost_usd),
    )


async def _extract_frames(
    video: Path,
    frame_dir: Path,
    *,
    duration: float,
    frame_count: int,
    settings: Settings,
) -> list[Path]:
    """Evenly spaced frames, the last one taken from the final second."""

    if duration <= 1:
        raise ValueError("render is too short for a second opinion")
    step = duration / frame_count
    times = [step * (index + 0.5) for index in range(frame_count - 1)]
    times.append(max(0.0, duration - 0.5))
    frames: list[Path] = []
    for index, at in enumerate(times):
        target = frame_dir / f"frame-{index:02d}.jpg"
        process = await spawn_process(
            [
                settings.ffmpeg_bin,
                "-hide_banner",
                "-nostats",
                "-loglevel",
                "error",
                "-y",
                "-ss",
                f"{at:.3f}",
                "-i",
                str(video),
                "-frames:v",
                "1",
                "-vf",
                f"scale={FRAME_WIDTH}:-2:flags=lanczos",
                "-q:v",
                "4",
                str(target),
            ]
        )
        await communicate_with_cleanup(
            process,
            timeout_seconds=FFMPEG_TIMEOUT_SECONDS,
            timeout_message="second opinion frame extraction timed out",
        )
        if process.returncode != 0 or not target.exists():
            raise ValueError("second opinion could not read a frame")
        frames.append(target)
    return frames
