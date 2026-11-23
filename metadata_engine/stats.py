"""Performance normalisation and metadata features, computed in code.

Performance is views per day since publish, divided by the median of the same
measure across that channel's eligible videos. A value of 2.0 means "twice as
good as this channel usually does", which keeps large channels from dominating.
"""

from __future__ import annotations

import re
import statistics
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from metadata_engine.store import VideoRecord

_HASHTAG = re.compile(r"#[\w]+", re.UNICODE)
_NUMBER = re.compile(r"\d")
_URL = re.compile(r"https?://", re.IGNORECASE)
_CAPS_WORD = re.compile(r"\b[A-Z]{3,}\b")
# Broad emoji ranges; good enough for counting presence and position.
_EMOJI = re.compile(
    "[\U0001f000-\U0001faff\U00002600-\U000027bf\U0001f900-\U0001f9ff⭐⬆⤴⤵]"
)
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


@dataclass(frozen=True)
class Scored:
    video: VideoRecord
    channel_title: str
    age_days: float
    views_per_day: float
    relative: float
    features: dict[str, Any]


def _emoji_position(title: str) -> str:
    found = [match.start() for match in _EMOJI.finditer(title)]
    if not found:
        return "none"
    stripped = title.rstrip()
    if _EMOJI.search(stripped[-2:]):
        return "end"
    if found[0] <= 1:
        return "start"
    return "middle"


def player_mentions(text: str, players: Iterable[str]) -> list[str]:
    lowered = text.casefold()
    return [
        name for name in players if re.search(rf"\b{re.escape(name)}\b", lowered)
    ]


def features(video: VideoRecord, players: list[str]) -> dict[str, Any]:
    title = video.title
    description = video.description
    title_tags = _HASHTAG.findall(title)
    desc_tags = _HASHTAG.findall(description)
    lines = [line for line in description.splitlines() if line.strip()]
    first_line_tags = _HASHTAG.findall(lines[0]) if lines else []
    last_line_tags = _HASHTAG.findall(lines[-1]) if lines else []
    names = player_mentions(title, players)
    return {
        "title_chars": len(title),
        "title_words": len(title.split()),
        "title_names_player": bool(names),
        "title_player_count": len(names),
        "title_has_number": bool(_NUMBER.search(title)),
        "title_is_question": "?" in title,
        "title_has_emoji": bool(_EMOJI.search(title)),
        "title_emoji_position": _emoji_position(title),
        "title_has_caps_word": bool(_CAPS_WORD.search(title)),
        "title_hashtag_count": len(title_tags),
        "desc_chars": len(description),
        "desc_lines": len(lines),
        "desc_hashtag_count": len(desc_tags),
        "desc_hashtags_first_line": bool(first_line_tags),
        "desc_hashtags_last_line": bool(last_line_tags) and len(lines) > 1,
        "desc_has_link": bool(_URL.search(description)),
        "hashtag_total": len(title_tags) + len(desc_tags),
        "tag_count": len(video.tags),
        "tag_chars": len(",".join(video.tags)),
        "publish_weekday": WEEKDAYS[video.published_at.weekday()],
        "publish_hour_utc": video.published_at.hour,
        "duration_seconds": video.duration_seconds,
        "hashtags": [tag.casefold() for tag in title_tags + desc_tags],
    }


def views_per_day(video: VideoRecord) -> tuple[float, float] | None:
    """(age in days, views per day), both measured at the last fetch.

    Statistics stop being refreshed once a video is 30 days old, so its stored
    view count belongs to the fetch time, not to now.
    """

    if video.view_count is None:
        return None
    age_days = (video.fetched_at - video.published_at).total_seconds() / 86_400
    if age_days <= 0:
        return None
    return age_days, video.view_count / age_days


def score(
    videos: Iterable[VideoRecord],
    *,
    min_age_days: int,
    min_videos_per_channel: int,
    shorts_only: bool,
    players: list[str],
    channel_titles: dict[str, str],
) -> list[Scored]:
    eligible: dict[str, list[tuple[VideoRecord, float, float]]] = defaultdict(list)
    for video in videos:
        if shorts_only and not video.is_short:
            continue
        measured = views_per_day(video)
        if measured is None or measured[0] < min_age_days:
            continue
        eligible[video.channel_id].append((video, *measured))
    scored: list[Scored] = []
    for channel_id, rows in eligible.items():
        if len(rows) < min_videos_per_channel:
            continue
        median = statistics.median(vpd for _, _, vpd in rows)
        if median <= 0:
            continue
        for video, age_days, vpd in rows:
            scored.append(
                Scored(
                    video=video,
                    channel_title=channel_titles.get(channel_id, channel_id),
                    age_days=age_days,
                    views_per_day=vpd,
                    relative=vpd / median,
                    features=features(video, players),
                )
            )
    return scored


def _median(values: list[float]) -> float | None:
    return round(statistics.median(values), 3) if values else None


def _split(
    scored: list[Scored], predicate: Callable[[Scored], bool]
) -> dict[str, Any]:
    yes = [item.relative for item in scored if predicate(item)]
    no = [item.relative for item in scored if not predicate(item)]
    with_median = _median(yes)
    without_median = _median(no)
    lift = (
        round(with_median / without_median, 2)
        if with_median is not None and without_median
        else None
    )
    return {
        "n_with": len(yes),
        "n_without": len(no),
        "median_rel_with": with_median,
        "median_rel_without": without_median,
        "lift": lift,
    }


def _buckets(
    scored: list[Scored], key: Callable[[Scored], Any], *, min_n: int = 3
) -> dict[str, Any]:
    groups: dict[Any, list[float]] = defaultdict(list)
    for item in scored:
        groups[key(item)].append(item.relative)
    return {
        str(name): {"n": len(values), "median_rel": _median(values)}
        for name, values in sorted(groups.items(), key=lambda pair: str(pair[0]))
        if len(values) >= min_n
    }


def _range_bucket(value: int | None, edges: list[int]) -> str:
    if value is None:
        return "unknown"
    for low, high in zip(edges, edges[1:], strict=False):
        if low <= value < high:
            return f"{low}-{high - 1}"
    return f"{edges[-1]}+"


def summarize(scored: list[Scored], *, min_hashtag_uses: int = 5) -> dict[str, Any]:
    """Aggregate statistics the analyst model reads. Pure function."""

    if not scored:
        return {"videos": 0}
    f = lambda name: (lambda item: bool(item.features[name]))  # noqa: E731
    hashtag_perf: dict[str, list[float]] = defaultdict(list)
    tag_counter: Counter[str] = Counter()
    for item in scored:
        for tag in set(item.features["hashtags"]):
            hashtag_perf[tag].append(item.relative)
        tag_counter.update(tag.casefold() for tag in item.video.tags)
    hashtags = sorted(
        (
            {"hashtag": tag, "n": len(values), "median_rel": _median(values)}
            for tag, values in hashtag_perf.items()
            if len(values) >= min_hashtag_uses
        ),
        key=lambda row: (-row["n"], row["hashtag"]),
    )[:30]
    channels = Counter(item.channel_title for item in scored)
    return {
        "videos": len(scored),
        "channels": len(channels),
        "videos_per_channel": dict(channels.most_common()),
        "note": "median_rel is views/day relative to the channel's own median (1.0 = typical)",
        "boolean_features": {
            name: _split(scored, f(name))
            for name in (
                "title_names_player",
                "title_has_number",
                "title_is_question",
                "title_has_emoji",
                "title_has_caps_word",
                "desc_hashtags_first_line",
                "desc_hashtags_last_line",
                "desc_has_link",
            )
        },
        "title_words": _buckets(scored, lambda i: _range_bucket(i.features["title_words"], [0, 4, 6, 8, 11, 15])),
        "title_chars": _buckets(scored, lambda i: _range_bucket(i.features["title_chars"], [0, 30, 45, 60, 80, 101])),
        "title_player_count": _buckets(scored, lambda i: min(i.features["title_player_count"], 3)),
        "title_emoji_position": _buckets(scored, lambda i: i.features["title_emoji_position"]),
        "title_hashtag_count": _buckets(scored, lambda i: min(i.features["title_hashtag_count"], 4)),
        "desc_hashtag_count": _buckets(scored, lambda i: _range_bucket(i.features["desc_hashtag_count"], [0, 1, 3, 6, 11, 20])),
        "desc_lines": _buckets(scored, lambda i: _range_bucket(i.features["desc_lines"], [0, 1, 2, 3, 5, 10])),
        "desc_chars": _buckets(scored, lambda i: _range_bucket(i.features["desc_chars"], [0, 50, 150, 400, 1000])),
        "tag_count": _buckets(scored, lambda i: _range_bucket(i.features["tag_count"], [0, 1, 6, 11, 21])),
        "publish_weekday": _buckets(scored, lambda i: i.features["publish_weekday"]),
        "publish_hour_utc_block": _buckets(scored, lambda i: f"{(i.features['publish_hour_utc'] // 4) * 4:02d}-{(i.features['publish_hour_utc'] // 4) * 4 + 3:02d}"),
        "duration_seconds": _buckets(scored, lambda i: _range_bucket(i.features["duration_seconds"], [0, 16, 31, 61, 121, 181])),
        "hashtags_by_use": hashtags,
        "most_common_tags": [tag for tag, _ in tag_counter.most_common(25)],
    }


def sample(scored: list[Scored], *, top: int, bottom: int) -> dict[str, list[dict[str, Any]]]:
    ordered = sorted(scored, key=lambda item: item.relative, reverse=True)

    def row(item: Scored) -> dict[str, Any]:
        return {
            "relative": round(item.relative, 2),
            "views_per_day": round(item.views_per_day, 1),
            "channel": item.channel_title,
            "title": item.video.title,
            "description_start": item.video.description[:300],
            "hashtags": item.features["hashtags"][:10],
            "tags": list(item.video.tags[:15]),
            "published_utc": f"{item.features['publish_weekday']} {item.features['publish_hour_utc']:02d}h",
            "duration_seconds": item.video.duration_seconds,
        }

    bottom_items = ordered[-bottom:] if bottom else []
    top_items = ordered[:top]
    bottom_items = [item for item in bottom_items if item not in top_items]
    return {"top": [row(i) for i in top_items], "bottom": [row(i) for i in bottom_items]}
