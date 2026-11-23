"""Routing a published Short into the channel's two standing playlists."""

from __future__ import annotations

from config import Settings
from services.youtube_playlists import (
    PlaylistCollection,
    playlist_ids_for,
    select_playlist_collections,
)


def _settings(**overrides) -> Settings:
    base = dict(
        mock_mode=True,
        youtube_playlist_id_goat_moments="PL_goat",
        youtube_playlist_id_next_gen="PL_nextgen",
        _env_file=None,
    )
    base.update(overrides)
    return Settings(**base)


def test_a_legend_routes_to_goat_moments() -> None:
    assert select_playlist_collections("Federer Serve vs Nadal Return 🤔 Who's Faster?") == (
        PlaylistCollection.GOAT_MOMENTS,
    )


def test_a_current_player_routes_to_next_gen() -> None:
    assert select_playlist_collections("Alcaraz's Epic Rally 🤯") == (
        PlaylistCollection.NEXT_GEN,
    )


def test_a_head_to_head_across_eras_joins_both() -> None:
    """The best performers name a legend and a current player in one title.

    Forcing a single choice would file "Nadal vs Alcaraz" under whichever list
    happened to win the tie and hide it from the other audience.
    """

    assert select_playlist_collections(
        "Rafael Nadal vs Carlos Alcaraz: Epic Rally #Shorts"
    ) == (PlaylistCollection.GOAT_MOMENTS, PlaylistCollection.NEXT_GEN)


def test_a_title_naming_nobody_is_left_unfiled() -> None:
    """Guessing a playlist from a title with no player is worse than none."""

    assert select_playlist_collections("Incredible rally at the net") == ()


def test_matching_ignores_case_and_possessives() -> None:
    assert select_playlist_collections("DJOKOVIC's slice") == (
        PlaylistCollection.GOAT_MOMENTS,
    )


def test_a_name_inside_another_word_is_not_a_match() -> None:
    """Substring matching would file anything containing a name fragment."""

    assert select_playlist_collections("Grandruudy applause at courtside") == ()


def test_only_configured_playlists_produce_an_id() -> None:
    """A half-configured channel files what it can and skips the rest."""

    settings = _settings(youtube_playlist_id_next_gen=None)

    assert playlist_ids_for(
        "Rafael Nadal vs Carlos Alcaraz: Epic Rally", settings=settings
    ) == ("PL_goat",)


def test_nothing_configured_means_nothing_to_do() -> None:
    settings = _settings(
        youtube_playlist_id_goat_moments=None,
        youtube_playlist_id_next_gen=None,
    )

    assert playlist_ids_for("Nadal vs Alcaraz", settings=settings) == ()


def test_both_ids_are_returned_for_a_cross_era_clip() -> None:
    assert playlist_ids_for(
        "Nadal vs Alcaraz", settings=_settings()
    ) == ("PL_goat", "PL_nextgen")
