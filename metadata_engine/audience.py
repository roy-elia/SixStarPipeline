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


# Words that name a shot; a clip whose moment text uses one reads as shot-led.
SHOT_WORDS = (
    "tweener",
    "drop shot",
    "passing shot",
    "return winner",
    "forehand",
    "backhand",
    "volley",
    "lob",
    "smash",
    "serve",
)

SEGMENT_GUIDANCE: dict[AudienceSegment, str] = {
    AudienceSegment.ALCARAZ_FANS: (
        "Viewer follows Alcaraz. Lead with his surname and the concrete action; "
        "keep the tone like a fan sharing a favourite moment."
    ),
    AudienceSegment.MATCHUP: (
        "Viewer follows the rivalry. Name both players in the title and frame the "
        "clip as an exchange between them, without saying who won."
    ),
    AudienceSegment.SHOT_FOCUS: (
        "Viewer searches for a specific shot. Lead with the player, then the exact "
        "shot word from the context; use that shot as a keyword tag."
    ),
    AudienceSegment.GENERAL: (
        "Viewer is a general tennis fan. Keep the wording plain and name the "
        "player and the action."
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
    if names == {"alcaraz"}:
        return AudienceSegment.ALCARAZ_FANS
    return AudienceSegment.GENERAL


def audience_prompt(segment: AudienceSegment) -> str:
    return f"Target viewer: {segment.value}. {SEGMENT_GUIDANCE[segment]}"
