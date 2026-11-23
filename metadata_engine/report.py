"""Compare your own Shorts by the backend and model that wrote their metadata.

Rows are keyed by (backend, model) so a model change inside one backend, such
as a different local Ollama model or a newer Claude model, shows as its own
row instead of blending into the backend's median.
"""

from __future__ import annotations

import statistics
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any

from metadata_engine.stats import views_per_day
from metadata_engine.store import Store, VideoRecord, parse_iso, utc_now

MIN_AGE_DAYS = 7
MIN_GROUP_SIZE = 20

# The two sides of the comparison. local_fallback is local-model output, so it
# counts with local here; it is also reported on its own row.
COMPARISON_GROUPS = {
    "claude": ("claude",),
    "local (incl. local_fallback)": ("local", "local_fallback"),
}

# An upload this old without a video id points at a broken link, not a slow
# publish.
UNLINKED_WARNING_HOURS = 24

UNLINKED_WARNING = (
    "Warning: {n} recorded upload(s) older than {hours} hours have no linked YouTube "
    "video id, so they cannot appear in this report. Renders that were rejected in "
    "review are never published and stay unlinked, but if you expected these to be "
    "live, the link to the publish ledger may be failing. Run `report --check-links` "
    "to list them."
)

BACKENDS = ("claude", "local", "local_fallback")
UNKNOWN_MODEL = "unknown"

MIXED_CAUTION = (
    "Caution: {group} mixes {what} ({values}). Its median blends them; read the "
    "per-model rows before drawing a conclusion."
)

DERIVED_SUPPRESSED = (
    "Views per day, medians and the backend comparison are derived YouTube "
    "metrics and stay hidden until YOUTUBE_DERIVED_METRICS_COMPLIANCE_ACCEPTED is "
    "true. Counts above come from the pipeline's own records."
)

CAUTION = (
    "Caution: {group} has {n} measurable videos (fewer than {minimum}). Shorts "
    "views are noisy, so this comparison is not yet reliable."
)


def check_links(store: Store) -> dict[str, Any]:
    """How many uploads are linked to a video id, and which are not."""

    rows = store.upload_link_rows()
    linked = [row for row in rows if row["youtube_video_id"]]
    return {
        "uploads": len(rows),
        "linked": len(linked),
        "linked_without_stats": sum(1 for row in linked if not row["has_stats"]),
        "unlinked": [
            {
                "thread_id": row["thread_id"],
                "render_id": row["render_id"],
                "backend": row["backend"],
                "recorded_at": row["recorded_at"],
            }
            for row in rows
            if not row["youtube_video_id"]
        ],
    }


def format_check_links(result: dict[str, Any]) -> str:
    lines = [
        "Upload link check",
        "",
        f"uploads recorded:            {result['uploads']}",
        f"linked to a YouTube video:   {result['linked']}",
        f"linked, no statistics yet:   {result['linked_without_stats']}",
        f"not linked:                  {len(result['unlinked'])}",
    ]
    if result["linked_without_stats"]:
        lines.append(
            "Linked videos without statistics get them on the next `collect`, provided "
            "own_channel is set in config/sources.yaml."
        )
    if result["unlinked"]:
        lines += ["", "Not linked (thread id, render id, backend, recorded at):"]
        lines += [
            f"  {row['thread_id']}  {row['render_id']}  {row['backend']}  {row['recorded_at']}"
            for row in result["unlinked"]
        ]
    return "\n".join(lines)


def stale_unlinked(store: Store, now: datetime, hours: int = UNLINKED_WARNING_HOURS) -> int:
    cutoff = now - timedelta(hours=hours)
    return sum(
        1
        for row in store.upload_link_rows()
        if not row["youtube_video_id"] and parse_iso(row["recorded_at"]) < cutoff
    )


def _model(row: Any) -> str:
    return row["writer_model"] or UNKNOWN_MODEL


def _group_key(row: Any) -> tuple[str, str]:
    return row["backend"], _model(row)


def _ordered(keys: set[tuple[str, str]]) -> list[tuple[str, str]]:
    # Every backend appears at least once, so an unused one still shows as zero.
    present = {backend for backend, _ in keys}
    keys = keys | {(backend, "-") for backend in BACKENDS if backend not in present}
    rank = {backend: index for index, backend in enumerate(BACKENDS)}
    return sorted(keys, key=lambda key: (rank.get(key[0], len(BACKENDS)), key[0], key[1]))


def build_report(
    store: Store, now: datetime | None = None, *, derived_allowed: bool = False
) -> dict[str, Any]:
    """Per-backend counts, plus derived medians only when ``derived_allowed``.

    ``derived_allowed`` is the pipeline's
    ``youtube_derived_metrics_compliance_accepted``: until Google accepts the
    derived-metrics amendment, ratios and comparisons built from API statistics
    are suppressed, as they are in the rest of the pipeline.
    """

    recorded = store.uploads()
    rows = store.upload_rows_with_stats()
    measured: dict[tuple[str, str], list[float]] = defaultdict(list)
    awaiting_stats: dict[tuple[str, str], int] = defaultdict(int)
    too_young: dict[tuple[str, str], int] = defaultdict(int)
    # The optimizer replaced the writer's draft with its deterministic fallback,
    # so the published metadata says nothing about the backend that was asked.
    replaced: dict[tuple[str, str], int] = defaultdict(int)
    # Claude-written Shorts only: the writer is the one that is told the segment.
    segment_measured: dict[str, list[float]] = defaultdict(list)
    # Playbook versions behind each backend's measurable videos.
    playbooks: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        key = _group_key(row)
        if row["pipeline_fallback_reason"]:
            replaced[key] += 1
            continue
        if row["view_count"] is None or row["published_at"] is None:
            awaiting_stats[key] += 1
            continue
        video = VideoRecord(
            video_id=row["youtube_video_id"], channel_id="", title="", description="",
            tags=(), published_at=parse_iso(row["published_at"]), duration_seconds=None,
            is_short=True, view_count=row["view_count"], like_count=None,
            comment_count=None, fetched_at=parse_iso(row["fetched_at"]),
        )
        result = views_per_day(video)
        if result is None or result[0] < MIN_AGE_DAYS:
            too_young[key] += 1
            continue
        measured[key].append(result[1])
        if row["backend"] == "claude" and row["audience_segment"]:
            segment_measured[row["audience_segment"]].append(result[1])
        if row["playbook_version"]:
            playbooks[row["backend"]].add(row["playbook_version"])

    recorded_counts: dict[tuple[str, str], int] = defaultdict(int)
    linked_counts: dict[tuple[str, str], int] = defaultdict(int)
    for row in recorded:
        key = _group_key(row)
        recorded_counts[key] += 1
        if row["youtube_video_id"]:
            linked_counts[key] += 1

    def group_row(values: list[float]) -> dict[str, Any]:
        median = round(statistics.median(values), 1) if values and derived_allowed else None
        return {"measurable_videos": len(values), "median_views_per_day": median}

    by_backend_and_model = [
        {
            "backend": backend,
            "model": model,
            "recorded": recorded_counts[(backend, model)],
            "uploaded_and_linked": linked_counts[(backend, model)],
            "awaiting_stats": awaiting_stats[(backend, model)],
            f"younger_than_{MIN_AGE_DAYS}_days": too_young[(backend, model)],
            "replaced_by_fallback": replaced[(backend, model)],
            **group_row(measured[(backend, model)]),
        }
        for backend, model in _ordered(set(recorded_counts))
    ]
    comparison = {}
    cautions = [] if derived_allowed else [DERIVED_SUPPRESSED]
    for name, members in COMPARISON_GROUPS.items() if derived_allowed else ():
        keys = [key for key in measured if key[0] in members and measured[key]]
        models = sorted({model for _, model in keys})
        comparison[name] = {
            **group_row([value for key in keys for value in measured[key]]),
            "models": models,
        }
        if comparison[name]["measurable_videos"] < MIN_GROUP_SIZE:
            cautions.append(CAUTION.format(
                group=name, n=comparison[name]["measurable_videos"], minimum=MIN_GROUP_SIZE,
            ))
        if len(models) > 1:
            cautions.append(MIXED_CAUTION.format(
                group=name, what="models", values=", ".join(models),
            ))
        versions = sorted({version for backend in members for version in playbooks[backend]})
        if len(versions) > 1:
            cautions.append(MIXED_CAUTION.format(
                group=name, what="playbook versions", values=", ".join(versions),
            ))
    segment_recorded: dict[str, int] = defaultdict(int)
    for row in recorded:
        if row["backend"] == "claude" and row["audience_segment"]:
            segment_recorded[row["audience_segment"]] += 1
    by_segment = [
        {
            "segment": segment,
            "recorded": segment_recorded[segment],
            **group_row(segment_measured[segment]),
        }
        for segment in sorted(set(segment_recorded) | set(segment_measured))
    ]
    for entry in by_segment if derived_allowed else ():
        if 0 < entry["measurable_videos"] < MIN_GROUP_SIZE:
            cautions.append(CAUTION.format(
                group=f"segment {entry['segment']}",
                n=entry["measurable_videos"],
                minimum=MIN_GROUP_SIZE,
            ))
    stale = stale_unlinked(store, now or utc_now())
    warnings = (
        [UNLINKED_WARNING.format(n=stale, hours=UNLINKED_WARNING_HOURS)] if stale else []
    )
    return {
        "derived_metrics": "shown" if derived_allowed else "suppressed",
        "warnings": warnings,
        "by_backend_and_model": by_backend_and_model,
        "comparison": comparison,
        "by_segment": by_segment,
        "cautions": cautions,
        "method": (
            f"Views per day since publish, measured at the last statistics fetch; "
            f"videos younger than {MIN_AGE_DAYS} days at that fetch are left out, "
            "as are videos whose draft the optimizer replaced with its deterministic "
            "fallback."
        ),
    }


def format_report(report: dict[str, Any]) -> str:
    lines = ["Own Shorts by metadata backend and model", ""]
    if report["warnings"]:
        lines += [*report["warnings"], ""]
    header = (
        f"{'backend':<16}{'model':<28}{'recorded':>9}{'linked':>8}{'measured':>10}"
        f"{'median views/day':>18}"
    )
    lines.append(header)
    for row in report["by_backend_and_model"]:
        median = row["median_views_per_day"]
        lines.append(
            f"{row['backend']:<16}{row['model']:<28}{row['recorded']:>9}"
            f"{row['uploaded_and_linked']:>8}{row['measurable_videos']:>10}"
            f"{'-' if median is None else median:>18}"
        )
    lines.append("")
    for name, row in report["comparison"].items():
        median = row["median_views_per_day"]
        lines.append(
            f"{name:<44}{'':>17}{row['measurable_videos']:>10}"
            f"{'-' if median is None else median:>18}"
        )
        if row["models"]:
            lines.append(f"  models: {', '.join(row['models'])}")
    if report.get("by_segment"):
        lines.append("")
        lines.append("Claude-written Shorts by audience segment")
        for row in report["by_segment"]:
            median = row["median_views_per_day"]
            lines.append(
                f"{row['segment']:<44}{row['recorded']:>9}{row['measurable_videos']:>10}"
                f"{'-' if median is None else median:>18}"
            )
    lines.append("")
    lines.append(report["method"])
    lines.extend(report["cautions"])
    return "\n".join(lines)
