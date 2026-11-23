"""Grounding matches roster names as whole words, not substrings."""

from __future__ import annotations

import pytest

import graph as pipeline_graph


def grounded(text: str) -> set[str]:
    return pipeline_graph._grounded_entities(text)


@pytest.mark.parametrize(
    "text",
    [
        "The ball lands right on the baseline.",
        "Both players stay behind their baselines.",
        "He tries to prune the rally short.",  # not "rune"
    ],
)
def test_names_inside_other_words_do_not_ground(text: str) -> None:
    assert grounded(text) == set()


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("The final is in Basel tonight.", {"basel"}),
        ("Basel's crowd is loud.", {"basel"}),
        ("Basel’s crowd is loud.", {"basel"}),  # curly apostrophe
        ("BASEL, indoor hard court.", {"basel"}),
        ("Rune wins the point.", {"rune"}),
    ],
)
def test_names_as_words_still_ground(text: str, expected: set[str]) -> None:
    assert grounded(text) == expected


@pytest.mark.parametrize(
    "text",
    ["Live from the US Open.", "us-open highlights", "#USOpen", "the U.S. Open"],
)
def test_multi_word_names_ground_across_separators(text: str) -> None:
    assert "usopen" in grounded(text)


def test_accented_and_hyphenated_names_ground() -> None:
    assert grounded("Alcaráz at Roland-Garròs") >= {"alcaraz", "rolandgarros"}
    assert "deminaur" in grounded("De Minaur chases it down")


def test_camel_case_hashtags_split_into_names() -> None:
    assert grounded("#AlcarazSinner rivalry") >= {"alcaraz", "sinner"}


def test_reach_expansion_no_longer_tags_basel_from_baseline() -> None:
    tokens = pipeline_graph._grounded_names_in(
        "Alcaraz steps inside the baseline.", pipeline_graph.GROUNDED_EVENT_NAMES
    )
    assert tokens == set()
