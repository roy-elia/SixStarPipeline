"""Verified-season marquee-tournament context for local discovery queries."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Literal
from zoneinfo import ZoneInfo


CALENDAR_VERSION = "atp-2026-v1"
CALENDAR_VALID_FROM = date(2026, 1, 1)
CALENDAR_VALID_THROUGH = date(2026, 11, 30)
SAFE_TOURNAMENT_NAME_PATTERN = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9 &'.,+\-]{1,59}$"
)


# A court almost never spells out the tournament. What it carries, repeated
# along every hoarding and read cleanly by OCR, is the title sponsor: a real
# Cincinnati clip OCRs as "Western & Southern" in four frames out of four and
# never as "Cincinnati". Matching only official names is why `visible_event_text`
# came back empty on every sampled run while the OCR itself was working. Each
# event is keyed on the branding actually visible on court as well as its name.
#
# Order decides ties, and the list is alphabetical so that stays predictable.
# The loosest alias is "us open", which degrades to "open" because the token
# scanner drops two-letter words; keeping US Open late means a more specific
# event wins whenever one is also on screen.
OCR_EVENT_NAMES = (
    "ATP Finals",
    "Australian Open",
    "Barcelona",
    "Basel",
    "Beijing",
    "Brisbane",
    "Cincinnati",
    "Doha",
    "Dubai",
    "Halle",
    "Indian Wells",
    "Madrid Open",
    "Miami Open",
    "Monte Carlo",
    "Paris Masters",
    "Queen's Club",
    "Roland Garros",
    "Rome Open",
    "Shanghai",
    "Stuttgart",
    "Tokyo",
    "Toronto",
    "US Open",
    "Vienna",
    "Washington",
    "Wimbledon",
)
OCR_EVENT_ALIASES = {
    "ATP Finals": ("atp finals", "nitto atp finals"),
    # No "aus open": it is not how the event brands itself, and it is one
    # edit away from "us open".
    "Australian Open": ("australian open", "melbourne park"),
    "Barcelona": ("barcelona open", "conde de godo", "barcelona"),
    "Basel": ("swiss indoors", "basel"),
    "Beijing": ("china open", "beijing"),
    "Brisbane": ("brisbane",),
    "Cincinnati": (
        "western & southern",
        "western and southern",
        "cincinnati open",
        "cincinnati",
    ),
    "Doha": ("qatar exxonmobil open", "qatar open"),
    "Dubai": ("dubai duty free", "dubai tennis", "dubai"),
    "Halle": ("terra wortmann open", "gerry weber open", "halle"),
    "Indian Wells": ("indian wells", "bnp paribas open"),
    "Madrid Open": ("madrid open", "mutua madrid", "madrid"),
    "Miami Open": ("miami open", "hard rock stadium"),
    "Monte Carlo": ("monte carlo", "rolex monte carlo"),
    "Paris Masters": ("rolex paris masters", "paris masters", "bercy"),
    "Queen's Club": ("queens club", "cinch championships", "hsbc championships"),
    "Roland Garros": ("roland garros", "french open"),
    "Rome Open": ("rome open", "italian open", "internazionali bnl", "foro italico"),
    "Shanghai": ("shanghai masters", "shanghai"),
    "Stuttgart": ("boss open", "stuttgart"),
    "Tokyo": ("japan open", "kinoshita group", "tokyo"),
    "Toronto": ("toronto", "canadian open", "national bank open"),
    "US Open": ("us open", "flushing meadows"),
    "Vienna": ("erste bank open", "vienna"),
    "Washington": ("citi open", "mubadala citi", "washington"),
    "Wimbledon": ("wimbledon", "all england"),
}


@dataclass(frozen=True, slots=True)
class TournamentContext:
    """One bounded search hint from a verified calendar or expiring override."""

    name: str
    year: int
    phase: Literal["upcoming", "active", "recent"]
    source: Literal["calendar", "override"]
    event_id: str = field(default="manual", compare=False)
    calendar_version: str = field(default=CALENDAR_VERSION, compare=False)
    timezone_name: str = field(default="UTC", compare=False)

    @property
    def cache_fingerprint(self) -> str:
        """Return lifecycle metadata that must partition discovery cache entries."""

        return ":".join(
            (
                self.calendar_version,
                self.event_id,
                str(self.year),
                self.phase,
                self.source,
            )
        )


@dataclass(frozen=True, slots=True)
class _TournamentWindow:
    event_id: str
    name: str
    starts_on: date
    ends_on: date
    timezone_name: str
    priority: int
    lead_days: int = 3


# Exact 2026 marquee-event dates. Unsupported seasons intentionally return no
# context until a reviewed calendar update or a time-bounded override is added.
_TOURNAMENT_WINDOWS = (
    _TournamentWindow(
        "australian-open-2026",
        "Australian Open",
        date(2026, 1, 18),
        date(2026, 2, 1),
        "Australia/Melbourne",
        100,
        8,
    ),
    _TournamentWindow(
        "indian-wells-2026",
        "Indian Wells",
        date(2026, 3, 4),
        date(2026, 3, 15),
        "America/Los_Angeles",
        85,
        5,
    ),
    _TournamentWindow(
        "miami-open-2026",
        "Miami Open",
        date(2026, 3, 18),
        date(2026, 3, 29),
        "America/New_York",
        80,
    ),
    _TournamentWindow(
        "monte-carlo-2026",
        "Monte Carlo Masters",
        date(2026, 4, 5),
        date(2026, 4, 12),
        "Europe/Monaco",
        75,
    ),
    _TournamentWindow(
        "madrid-open-2026",
        "Madrid Open",
        date(2026, 4, 22),
        date(2026, 5, 3),
        "Europe/Madrid",
        80,
    ),
    _TournamentWindow(
        "italian-open-2026",
        "Italian Open",
        date(2026, 5, 6),
        date(2026, 5, 17),
        "Europe/Rome",
        85,
    ),
    _TournamentWindow(
        "roland-garros-2026",
        "Roland Garros",
        date(2026, 5, 24),
        date(2026, 6, 7),
        "Europe/Paris",
        100,
        7,
    ),
    _TournamentWindow(
        "wimbledon-2026",
        "Wimbledon",
        date(2026, 6, 29),
        date(2026, 7, 12),
        "Europe/London",
        100,
        7,
    ),
    _TournamentWindow(
        "canada-masters-2026",
        "National Bank Open",
        date(2026, 8, 2),
        date(2026, 8, 12),
        "America/Toronto",
        80,
    ),
    _TournamentWindow(
        "cincinnati-2026",
        "Cincinnati Open",
        date(2026, 8, 13),
        date(2026, 8, 23),
        "America/New_York",
        85,
    ),
    _TournamentWindow(
        "us-open-2026",
        "US Open",
        date(2026, 8, 31),
        date(2026, 9, 13),
        "America/New_York",
        100,
        7,
    ),
    _TournamentWindow(
        "shanghai-2026",
        "Shanghai Masters",
        date(2026, 10, 7),
        date(2026, 10, 18),
        "Asia/Shanghai",
        85,
    ),
    _TournamentWindow(
        "paris-masters-2026",
        "Paris Masters",
        date(2026, 10, 26),
        date(2026, 11, 1),
        "Europe/Paris",
        85,
    ),
    _TournamentWindow(
        "atp-finals-2026",
        "ATP Finals",
        date(2026, 11, 15),
        date(2026, 11, 22),
        "Europe/Rome",
        95,
        5,
    ),
)


def normalize_tournament_name(value: str) -> str:
    """Return a safe compact tournament label for a shell-free search value."""

    normalized = " ".join(value.strip().split())
    if SAFE_TOURNAMENT_NAME_PATTERN.fullmatch(normalized) is None:
        raise ValueError(
            "tournament override must use 2-60 safe ASCII search characters"
        )
    return normalized


def resolve_tournament_context(
    as_of: date | datetime,
    *,
    enabled: bool = True,
    override: str | None = None,
    override_year: int | None = None,
    override_expires_at: datetime | None = None,
    grace_days: int = 7,
) -> TournamentContext | None:
    """Resolve one current event hint without external I/O or stale projection."""

    if not enabled:
        return None
    if not 0 <= grace_days <= 14:
        raise ValueError("tournament grace period must be between 0 and 14 days")
    instant = _aware_utc_instant(as_of)
    utc_date = instant.date()

    if override:
        if override_year is None or override_expires_at is None:
            raise ValueError(
                "tournament override requires an event year and aware expiry"
            )
        if override_expires_at.tzinfo is None:
            raise ValueError("tournament override expiry must include a timezone")
        if instant > override_expires_at.astimezone(timezone.utc):
            return None
        normalized = normalize_tournament_name(override)
        event_slug = re.sub(r"[^a-z0-9]+", "-", normalized.casefold()).strip("-")
        return TournamentContext(
            name=normalized,
            year=override_year,
            phase="active",
            source="override",
            event_id=f"override-{event_slug}-{override_year}",
            calendar_version="operator-override-v1",
            timezone_name="UTC",
        )

    if not CALENDAR_VALID_FROM <= utc_date <= CALENDAR_VALID_THROUGH:
        return None

    candidates: list[
        tuple[int, int, int, _TournamentWindow, Literal["upcoming", "active", "recent"]]
    ] = []
    for window in _TOURNAMENT_WINDOWS:
        local_date = instant.astimezone(ZoneInfo(window.timezone_name)).date()
        if window.starts_on <= local_date <= window.ends_on:
            phase: Literal["upcoming", "active", "recent"] = "active"
            phase_rank = 3
            distance = 0
        elif (
            window.starts_on - timedelta(days=window.lead_days)
            <= local_date
            < window.starts_on
        ):
            phase = "upcoming"
            phase_rank = 2
            distance = (window.starts_on - local_date).days
        elif (
            window.ends_on
            < local_date
            <= window.ends_on + timedelta(days=grace_days)
        ):
            phase = "recent"
            phase_rank = 1
            distance = (local_date - window.ends_on).days
        else:
            continue
        candidates.append((phase_rank, window.priority, -distance, window, phase))

    if not candidates:
        return None
    _, _, _, selected, selected_phase = max(
        candidates,
        key=lambda candidate: candidate[:3],
    )
    return TournamentContext(
        name=selected.name,
        year=selected.starts_on.year,
        phase=selected_phase,
        source="calendar",
        event_id=selected.event_id,
        calendar_version=CALENDAR_VERSION,
        timezone_name=selected.timezone_name,
    )


def _aware_utc_instant(value: date | datetime) -> datetime:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError("tournament context timestamp must include a timezone")
        return value.astimezone(timezone.utc)
    return datetime(value.year, value.month, value.day, 12, tzinfo=timezone.utc)
