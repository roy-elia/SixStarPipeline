"""Tests for deterministic, bounded tennis tournament context."""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from services.tennis_calendar import TournamentContext, resolve_tournament_context


def test_wimbledon_remains_current_during_post_event_grace_period() -> None:
    assert resolve_tournament_context(date(2026, 7, 13)) == TournamentContext(
        name="Wimbledon",
        year=2026,
        phase="recent",
        source="calendar",
    )
    assert resolve_tournament_context(date(2026, 7, 13), grace_days=0) is None


@pytest.mark.parametrize(
    ("on_date", "expected_name", "expected_phase"),
    [
        (date(2026, 1, 10), "Australian Open", "upcoming"),
        (date(2026, 3, 20), "Miami Open", "active"),
        (date(2026, 6, 1), "Roland Garros", "active"),
        (date(2026, 9, 7), "US Open", "active"),
        (date(2026, 11, 15), "ATP Finals", "active"),
    ],
)
def test_seasonal_tournament_resolution_is_deterministic(
    on_date: date,
    expected_name: str,
    expected_phase: str,
) -> None:
    context = resolve_tournament_context(on_date)

    assert context is not None
    assert context.name == expected_name
    assert context.year == on_date.year
    assert context.phase == expected_phase
    assert context.source == "calendar"


def test_safe_tournament_override_is_normalized_and_used() -> None:
    context = resolve_tournament_context(
        date(2026, 12, 15),
        override="  Queen's   Club  ",
        override_year=2026,
        override_expires_at=datetime(2026, 12, 31, tzinfo=timezone.utc),
    )

    assert context == TournamentContext(
        name="Queen's Club",
        year=2026,
        phase="active",
        source="override",
    )


def test_unsafe_tournament_override_is_rejected() -> None:
    with pytest.raises(ValueError, match="safe ASCII"):
        resolve_tournament_context(
            date(2026, 7, 13),
            override="Wimbledon; rm -rf /",
            override_year=2026,
            override_expires_at=datetime(2026, 7, 31, tzinfo=timezone.utc),
        )


def test_disabled_tournament_context_returns_none() -> None:
    assert (
        resolve_tournament_context(
            date(2026, 7, 13),
            enabled=False,
            override="Wimbledon",
        )
        is None
    )


def test_unsupported_future_season_returns_no_context() -> None:
    assert resolve_tournament_context(date(2027, 7, 13)) is None


def test_override_requires_year_and_aware_expiry() -> None:
    with pytest.raises(ValueError, match="requires an event year"):
        resolve_tournament_context(date(2026, 7, 13), override="Wimbledon")
    with pytest.raises(ValueError, match="include a timezone"):
        resolve_tournament_context(
            date(2026, 7, 13),
            override="Wimbledon",
            override_year=2026,
            override_expires_at=datetime(2026, 7, 31),
        )


def test_expired_override_is_ignored() -> None:
    assert (
        resolve_tournament_context(
            datetime(2026, 8, 1, tzinfo=timezone.utc),
            override="Wimbledon",
            override_year=2026,
            override_expires_at=datetime(2026, 7, 31, tzinfo=timezone.utc),
        )
        is None
    )
