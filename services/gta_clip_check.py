"""Claude's look at a source window before Six Star accepts it.

Six Star reposts GTA 6 gameplay only. Captions are weak evidence: an older GTA
clip can carry #gta6, and a clip where nothing happens can carry "insane".
This check shows Claude frames from the window the analysis chose and rejects
the source when the footage is GTA 5 or another older GTA, is not gameplay at
all, is a creator talking over gameplay, or has no moment worth watching.

The answer is two fixed enums and a boolean, so no model-written text reaches a log,
prompt or chat. A failure to run the check (no key, spend block, refusal,
timeout) is never a verdict: the caller skips the source for that cycle.

Built-in negative examples live in ``NEGATIVE_EXAMPLES``. Each one is a clip
the owner rejected, described in words, so the next clip like it is caught
before it is rendered.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

PROMPT_VERSION = 1

# Clips the owner rejected in Telegram review, in words. Add one line per
# rejection that the check should have caught.
NEGATIVE_EXAMPLES: tuple[str, ...] = (
    # 2026-11-24, the first Six Star candidate: @example_creator_t video
    # 7000000000000000013, "GTA 6 tank gameplay and 6 star wanted level".
    # The owner rejected it: "nothing was happening, no concept behind the
    # video", and it did not read as GTA 6.
    "A streamer's face-cam fills the top half and big burned-in subtitles "
    "carry their commentary, while the gameplay below is just a tank driving "
    "down an empty sandy road: no chase, no crash, no fight, no payoff. The "
    "point of the clip was the talking, which a cut-down repost loses.",
)

PROMPT = """These {frame_count} frames are taken in order from one candidate
source clip for Six Star, a YouTube channel that reposts GTA 6 (Grand Theft
Auto VI, released November 2026) gameplay only. The last frame is from the end
of the clip. Judge the game footage only; ignore black bars and any text laid
over the footage.

game:
- "gta6": GTA 6 gameplay. GTA 6 is set in the state of Leonida: Vice City,
  the Keys, swamps and small Florida-style towns, with Lucia and Jason as the
  protagonists. Lighting, crowds and detail look a generation newer than GTA 5.
- "older_gta": GTA 5, GTA Online, a GTA RP or FiveM server, or an older GTA.
  Signs: Los Santos or Blaine County (the Vinewood sign, Mount Chiliad, the
  Sandy Shores desert), GTA 5's HUD (a square minimap at the bottom left with
  health and armour bars under it), Michael, Franklin or Trevor, GTA Online
  menus, or player names floating over heads.
- "other_game": a different game.
- "not_gameplay": real-life footage, a menu, map or loading screen, a
  slideshow or still image, or a face-cam that covers most of the game.
- "unsure": it is GTA, but you cannot tell GTA 6 from an older one.

moment:
- "clear_moment": something happens that a viewer would watch for: a chase,
  crash, stunt, fight, escape, physics or ragdoll moment, a funny NPC
  reaction, or a striking detail being shown off. The frames change and the
  clip has a point.
- "nothing_happens": no event and no concept. Clips the channel owner already
  rejected for this:
{negative_examples}
- "unsure": you cannot tell from these frames.

commentary: true when a creator's face-cam or talking head takes up a large
part of the frame (a quarter or more) in most frames, or when the clip is
mainly someone talking over gameplay with their words as burned-in subtitles.
A small corner face-cam in a gameplay clip is not commentary.

Answer "unsure" rather than guess, and commentary false unless it is clear."""


class GtaClipVerdict(BaseModel):
    """The only fields Claude returns."""

    model_config = ConfigDict(extra="forbid")

    game: Literal["gta6", "older_gta", "other_game", "not_gameplay", "unsure"]
    moment: Literal["clear_moment", "nothing_happens", "unsure"]
    commentary: bool


OLDER_GTA_REASON = "clip check: footage looks like GTA 5 or an older GTA, not GTA 6"
NOT_GTA6_REASON = "clip check: footage is not GTA 6 gameplay"
NOTHING_HAPPENS_REASON = "clip check: nothing happens in the clip"
COMMENTARY_REASON = "clip check: face-cam commentary, not a gameplay moment"


def build_prompt(frame_count: int) -> str:
    examples = "\n".join(f"  * {example}" for example in NEGATIVE_EXAMPLES)
    return PROMPT.format(frame_count=frame_count, negative_examples=examples)


def rejection_reason(verdict: GtaClipVerdict) -> str | None:
    """Fixed rejection text for a failing verdict, or ``None`` when it passes.

    An "unsure" game passes: the caption filter has already required the
    source to say GTA 6, and Telegram review still sees every clip.
    """

    if verdict.game == "older_gta":
        return OLDER_GTA_REASON
    if verdict.game in {"other_game", "not_gameplay"}:
        return NOT_GTA6_REASON
    if verdict.commentary:
        return COMMENTARY_REASON
    if verdict.moment == "nothing_happens":
        return NOTHING_HAPPENS_REASON
    return None
