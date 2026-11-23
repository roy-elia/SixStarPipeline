"""File a published Short into the channel's two standing playlists.

Playlists were configured in `.env` months before anything read them, so every
run logged "ignoring 2 unrecognized .env key(s)" and no video was ever filed.
This module owns the decision only: which collections a title belongs to, and
which configured ids that resolves to. The insert itself lives with the
publisher, because it needs the access token.

Routing is on player name because that is what the titles reliably carry and
what the grounding check already constrains. A clip naming players from both
eras joins both collections: the head-to-head titles are the channel's best
performers, and filing "Nadal vs Alcaraz" under one era would hide it from the
other audience.
"""

from __future__ import annotations

import re
from enum import Enum
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - import cycle guard, typing only
    from config import Settings


class PlaylistCollection(Enum):
    """A standing playlist on the destination channel."""

    GOAT_MOMENTS = "goat_moments"
    NEXT_GEN = "next_gen"


#: The players the channel files under GOAT Moments. Deliberately small: these
#: are the careers the audience already reads as historic.
GOAT_PLAYERS: frozenset[str] = frozenset(
    {"federer", "nadal", "djokovic", "murray"}
)

#: Everyone else the grounding vocabulary recognises. Kept as an explicit list
#: rather than "not a GOAT" so an unrecognised name files nowhere instead of
#: defaulting into a playlist it was never checked against.
NEXT_GEN_PLAYERS: frozenset[str] = frozenset(
    {
        "alcaraz",
        "sinner",
        "zverev",
        "medvedev",
        "shelton",
        "fritz",
        "rune",
        "ruud",
        "tsitsipas",
        "rublev",
        "draper",
        "fonseca",
        "kyrgios",
        "deminaur",
    }
)

_COLLECTION_ROSTERS: tuple[tuple[PlaylistCollection, frozenset[str]], ...] = (
    (PlaylistCollection.GOAT_MOMENTS, GOAT_PLAYERS),
    (PlaylistCollection.NEXT_GEN, NEXT_GEN_PLAYERS),
)


def _names_in(text: str) -> set[str]:
    """Surnames present as whole words, so "ruud" cannot match "Grandruudy"."""

    return set(re.findall(r"[a-z]+", text.casefold()))


def select_playlist_collections(title: str) -> tuple[PlaylistCollection, ...]:
    """Which collections this title belongs to, in taxonomy order.

    Returns empty when no recognised player is named. A title the vocabulary
    does not recognise is filed nowhere rather than guessed into a playlist.
    """

    words = _names_in(title or "")
    return tuple(
        collection
        for collection, roster in _COLLECTION_ROSTERS
        if words & roster
    )


def playlist_ids_for(title: str, *, settings: "Settings") -> tuple[str, ...]:
    """Resolve the title's collections to the playlist ids actually configured.

    A collection with no configured id is skipped rather than failing, so a
    half-configured channel files what it can.
    """

    configured = {
        PlaylistCollection.GOAT_MOMENTS: settings.youtube_playlist_id_goat_moments,
        PlaylistCollection.NEXT_GEN: settings.youtube_playlist_id_next_gen,
    }
    ids = []
    for collection in select_playlist_collections(title):
        playlist_id = (configured.get(collection) or "").strip()
        if playlist_id:
            ids.append(playlist_id)
    return tuple(ids)
