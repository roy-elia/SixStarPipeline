"""Deterministic, identifier-free diagnostics for failed discovery runs."""

from __future__ import annotations

import re
from collections.abc import Sequence


#: A gate only counts when it actually removed something. The filters log one
#: line each, and only when their own count is non-zero, so the count is the
#: evidence: "Filtered 9 candidates below 15,000 views." Matching these instead
#: of the whole run log is what keeps an ordinary progress line - "top clip has
#: 412000 views." - from registering as a rejection.
_REJECTION_COUNT_PATTERN = re.compile(r"^\s*(?:filtered|held|rejected)\s+(\d+)\b")
#: Per-source verdicts name one candidate rather than counting a batch.
_SINGLE_REJECTION_PATTERN = re.compile(r"^\s*rejected\s+(?:source|mined)\b")

_REASON_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "no_sources_returned",
        (
            "source videos were returned",
            "search returned no candidates",
        ),
    ),
    (
        # Anchored on the number the floor is expressed in. "views." alone
        # matched any line that happened to end in a view count.
        "view_floor",
        (r"candidates below [\d,]+ views",),
    ),
    (
        "already_used",
        (
            "already published or queued",
            "already seen in preferred-profile discovery",
            "duplicate source candidates",
        ),
    ),
    (
        # A pool suppressed by earlier verdicts is a stale-source problem, not a
        # threshold problem, so it cannot share a code with the live gates. It
        # runs on every repeat cycle and can remove most of the pool; uncounted,
        # it let whichever small gate survived look like the binding one.
        "previously_rejected",
        ("rejected by an unexpired local analysis verdict",),
    ),
    (
        "reviewer_rejected",
        ("rejected in telegram earlier today",),
    ),
    (
        "rights_excluded",
        (
            "approved reuse-rights account list",
            "excluded only by reuse-rights controls",
        ),
    ),
    (
        "high_edit_incoherent",
        (
            "high-edit transition safety ceiling",
            "high-edit source",
            "high-edit preview",
            "one coherent moment",
            "too many transitions",
        ),
    ),
    (
        "vision_unavailable",
        (
            "vision assessment is unavailable",
            "vision assessment is unavailable for preview",
            "stopped local analysis after the vision candidate limit",
        ),
    ),
    (
        "semantic_quality",
        (
            "without strong tennis action signals",
            "pre-edited ranking",
            "without vision-confirmed active tennis points",
            "does not show an active tennis point",
            "does not preserve a complete point",
            "ranking or list format",
            "large obstructive text",
        ),
    ),
    (
        # Every entry is anchored to the phrase the filter actually logs.
        # "source duration" and "older than" on their own also matched lines
        # reporting that a source had passed.
        "technical_quality",
        (
            "candidates below the local media quality threshold",
            "combined media quality score is too low",
            r"candidates outside [\d.]+-[\d.]+s",
            "candidates older than",
            "younger than",
            "weighted engagement threshold",
            "during local media validation",
            # The hard-requirement gates reject under their own messages now
            # instead of "local analysis failed (ValueError)". They are media
            # judgments, so they bill to the same code as the other quality
            # gates; unmatched, their rejections would vanish from the funnel
            # ledger, the reasons snapshot and scout_failed reason counts.
            "duration is outside configured bounds",
            "resolution is too low",
            "frame rate is too low",
            "bitrate is too low",
            "beyond its native resolution",
            "ambiguous pre-cropped aspect ratio",
        ),
    ),
    (
        "watermark_repair_unavailable",
        (
            "foreign social watermark",
            "creator branding was detected",
            "clean-source substitution failed",
            "no safe local same-moment profile",
        ),
    ),
    (
        "local_analysis_failed",
        (
            "local analysis failed",
            "could not finalize its private cache state",
        ),
    ),
    (
        "provider_unavailable",
        (
            "scout discovery failed with",
            "fallback search failed with",
            "broad youtube search failed with",
        ),
    ),
)

_EXHAUSTION_PHRASE = "scout found no source videos that met the quality gates"
#: Failures that stop discovery without rejecting any one candidate. They carry
#: no count of their own, so they register once rather than being discarded
#: alongside ordinary progress lines.
_UNCOUNTED_FAILURE_CODES = frozenset(
    {
        "no_sources_returned",
        "vision_unavailable",
        "provider_unavailable",
        "local_analysis_failed",
    }
)
_UNCOUNTED_FAILURE_PATTERNS: tuple[str, ...] = tuple(
    pattern
    for code, patterns in _REASON_PATTERNS
    if code in _UNCOUNTED_FAILURE_CODES
    for pattern in patterns
)


def count_discovery_failure_reasons(
    logs: Sequence[object],
    *,
    limit: int = 8,
) -> tuple[tuple[str, int], ...]:
    """Map private logs to safe codes and how many candidates each removed.

    Presence cannot rank gates against each other: several legitimately fire in
    one run, so a per-run tally of which codes appeared reads like a ranking
    while saying only that the phrases occurred. The counts are what name the
    gate that is actually rejecting everything, which is the question worth
    asking when nothing has published for a week.

    A failure that rejects no individual candidate - a provider outage, an
    exhausted search - still registers once, so it cannot go unseen.
    """

    if limit < 1:
        raise ValueError("diagnostic reason limit must be positive")
    totals: dict[str, int] = {}
    saw_exhaustion = False
    for entry in logs:
        line = str(entry).strip()
        lowered = line.casefold()
        if _EXHAUSTION_PHRASE in lowered:
            saw_exhaustion = True
        counted = _REJECTION_COUNT_PATTERN.match(lowered)
        if counted is not None:
            weight = int(counted.group(1))
        elif _SINGLE_REJECTION_PATTERN.match(lowered):
            weight = 1
        elif _line_is_an_uncounted_failure(lowered):
            weight = 1
        else:
            # Neither a rejection nor a failure: a progress line cannot be a gate.
            continue
        if weight <= 0:
            continue
        for code, patterns in _REASON_PATTERNS:
            if any(_matches(pattern, lowered) for pattern in patterns):
                totals[code] = totals.get(code, 0) + weight
    if not totals and saw_exhaustion:
        return (("quality_gate_exhausted", 1),)
    ranked = sorted(totals.items(), key=lambda item: (-item[1], item[0]))
    return tuple(ranked[:limit])


def classify_discovery_failure_logs(
    logs: Sequence[object],
    *,
    limit: int = 8,
) -> tuple[str, ...]:
    """Map verbose private logs to a bounded set of safe operational codes."""

    counted = count_discovery_failure_reasons(logs, limit=limit)
    ordered = [code for code, _weight in counted]
    # Report in taxonomy order, which is the order callers have always seen.
    known = [code for code, _patterns in _REASON_PATTERNS if code in ordered]
    return tuple(known + [code for code in ordered if code not in known])[:limit]


def _line_is_an_uncounted_failure(lowered: str) -> bool:
    """Whether a line reports a failure that removed no individual candidate."""

    return any(
        _matches(pattern, lowered) for pattern in _UNCOUNTED_FAILURE_PATTERNS
    )


def _matches(pattern: str, lowered: str) -> bool:
    """Substring for plain phrases, regex for the anchored, numeric ones."""

    if any(character in pattern for character in "[\\"):
        return re.search(pattern, lowered) is not None
    return pattern in lowered
