"""Audience segments for the metadata writer.

A segment is a fixed label chosen in code from facts the pipeline already
grounded (the allowed players and the clip's moment). The writer is told the
label and the fixed guidance below; no scraped, reviewer or trend text is used.
"""

from __future__ import annotations

from collections.abc import Iterable
from enum import Enum


class AudienceSegment(str, Enum):
    ALCARAZ_FANS = "alcaraz_fans"
    MATCHUP = "matchup"
    SHOT_FOCUS = "shot_focus"
    GENERAL = "general"


# Words that name an action; a clip whose moment text uses one reads as action-led.
SHOT_WORDS = (
    "police chase",
    "wanted level",
    "stunt",
    "crash",
    "getaway",
    "shootout",
    "helicopter",
    "tank",
)

SEGMENT_GUIDANCE: dict[AudienceSegment, str] = {
    AudienceSegment.ALCARAZ_FANS: (
        "Viewer follows Jason. Lead with his name and the concrete action; "
        "keep the tone like a fan sharing a favourite moment."
    ),
    AudienceSegment.MATCHUP: (
        "Viewer follows the matchup. Name both characters in the title and frame the "
        "clip as an exchange between them, without saying who came out ahead."
    ),
    AudienceSegment.SHOT_FOCUS: (
        "Viewer searches for a specific action. Lead with the character, then the exact "
        "action word from the context; use that action as a keyword tag."
    ),
    AudienceSegment.GENERAL: (
        "Viewer is a general GTA 6 fan. Keep the wording plain and name the "
        "character and the action."
    ),
}


def select_segment(players: Iterable[str], moment: str = "") -> AudienceSegment:
    """Pick one segment deterministically from grounded players and the moment."""

    names = {name.casefold() for name in players}
    if len(names) >= 2:
        return AudienceSegment.MATCHUP
    lowered = moment.casefold()
    if names and any(word in lowered for word in SHOT_WORDS):
        return AudienceSegment.SHOT_FOCUS
    if names == {"jason"}:
        return AudienceSegment.ALCARAZ_FANS
    return AudienceSegment.GENERAL


def audience_prompt(segment: AudienceSegment) -> str:
    return f"Target viewer: {segment.value}. {SEGMENT_GUIDANCE[segment]}"
