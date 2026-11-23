"""Public metadata capture for competing tennis channels.

The channel has five published videos. No amount of measuring those five will
say which title shapes earn distribution, because five is not a sample. Other
channels in the same niche have published thousands, and their titles, tags and
view counts are public.

Two things make this worth storing rather than reading once:

Views are meaningless until they are normalized. A 2.1M-subscriber broadcaster
pulling 700k views says nothing about its title - it says the channel is large.
The same title on a 40k-subscriber channel would be evidence. So every video is
scored against the median of its OWN channel, which cancels channel size out and
leaves the part attributable to the video.

And a pattern is only interesting if it repeats. One capture is a snapshot; a
ledger accumulating over weeks is what separates a durable format from one clip
that happened to travel.

This module reads public metadata only. It never downloads media, never sends
anything, and never touches the publishing credentials.
"""

from __future__ import annotations

import json
import re
import sqlite3
import statistics
import sys
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

from config import Settings, get_settings
from services.checkpoint_security import (
    dedicated_storage_path,
    ensure_dedicated_storage_directory,
    migrate_legacy_sqlite,
    secure_private_file,
)
from services.subprocess_security import (
    communicate_with_cleanup,
    resolve_executable,
    spawn_process,
)


YOUTUBE_HANDLE_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
COMPETITOR_OUTPUT_TEMPLATE = (
    "%(.{id,title,description,tags,duration,width,height,fps,view_count,"
    "like_count,comment_count,upload_date,channel,channel_id,"
    "channel_follower_count})j"
)
MAX_COMPETITOR_OUTPUT_BYTES = 4 * 1024 * 1024
MAX_PROCESS_ERROR_CHARS = 500
_HASHTAG_PATTERN = re.compile(r"(?<![A-Za-z0-9_])#([A-Za-z0-9_]{2,50})")
_CONTROL_PATTERN = re.compile(r"[\x00-\x1f\x7f]")
_EMOJI_PATTERN = re.compile(
    "[\U0001f300-\U0001faff\U00002600-\U000027bf\U0001f1e6-\U0001f1ff]"
)
#: A pattern seen once is an anecdote. Below this it is not reported at all.
MIN_PATTERN_SAMPLES = 3
#: Channels below this are dropped: a handful of videos gives a median too noisy
#: to normalize against, and normalizing is the whole point.
MIN_CHANNEL_VIDEOS = 5
#: A pattern on nearly every video of a channel is that channel's boilerplate,
#: not a decision taken per video. It cannot explain why one of those videos beat
#: the others, and it scores 1.00x by construction. Measured on a real capture,
#: 25 of 25 videos carried the same eighteen tags and they filled the entire
#: ranking, burying the handful of tags actually chosen per video.
MAX_CHANNEL_PATTERN_COVERAGE = 0.8


@dataclass(frozen=True, slots=True)
class CompetitorVideo:
    """One public video record from a competing channel."""

    video_id: str
    channel_id: str
    channel_title: str | None
    channel_followers: int | None
    title: str
    description: str
    tags: tuple[str, ...]
    duration_seconds: float | None
    view_count: int
    like_count: int | None
    comment_count: int | None
    published_on: str | None
    width: int | None = None
    height: int | None = None
    fps: float | None = None

    @property
    def hashtags(self) -> tuple[str, ...]:
        found = _HASHTAG_PATTERN.findall(f"{self.title}\n{self.description}")
        return tuple(dict.fromkeys(tag.casefold() for tag in found))


@dataclass(frozen=True, slots=True)
class ChannelProfile:
    """What a channel's recent uploads are made of, measured not guessed."""

    handle: str
    channel_title: str
    subscribers: int
    videos: int
    median_height: float
    median_fps: float
    median_duration: float
    vertical_share: float
    median_views: float

    def as_line(self) -> str:
        return (
            f"{self.handle:<24}{self.subscribers:>9,}{self.videos:>4}"
            f"{self.median_height:>8.0f}{self.median_fps:>5.0f}"
            f"{self.median_duration:>6.0f}{self.vertical_share * 100:>6.0f}%"
            f"{self.median_views:>11,.0f}"
        )


@dataclass(frozen=True, slots=True)
class QualityBar:
    """A production bar derived from reference channels rather than invented.

    "Their level" is a measurement, not an opinion, so the bar is read off the
    channels named as the reference. Hardcoding 1080p or 30fps would encode a
    guess about what good looks like; reading it means the bar moves when the
    reference does.
    """

    min_height: float
    min_fps: float
    min_duration: float
    max_duration: float
    min_vertical_share: float

    @classmethod
    def from_references(cls, profiles: Sequence[ChannelProfile]) -> "QualityBar":
        if not profiles:
            raise ValueError("a quality bar needs at least one reference channel")
        durations = [profile.median_duration for profile in profiles]
        return cls(
            # The weakest reference sets the floor. Taking the strongest would
            # hold peers to a standard one of the references does not meet.
            min_height=min(profile.median_height for profile in profiles),
            min_fps=min(profile.median_fps for profile in profiles),
            min_duration=min(durations) * 0.5,
            max_duration=max(durations) * 2.0,
            min_vertical_share=0.9,
        )

    def audition(self, profile: ChannelProfile) -> tuple[bool, tuple[str, ...]]:
        """Return whether a channel clears the bar, and every reason it does not."""

        failures: list[str] = []
        if profile.median_height < self.min_height:
            failures.append(
                f"height {profile.median_height:.0f} < {self.min_height:.0f}"
            )
        if profile.median_fps < self.min_fps:
            failures.append(f"fps {profile.median_fps:.0f} < {self.min_fps:.0f}")
        if not self.min_duration <= profile.median_duration <= self.max_duration:
            failures.append(
                f"duration {profile.median_duration:.0f}s outside "
                f"{self.min_duration:.0f}-{self.max_duration:.0f}s"
            )
        if profile.vertical_share < self.min_vertical_share:
            failures.append(f"vertical {profile.vertical_share * 100:.0f}%")
        return (not failures, tuple(failures))


@dataclass(frozen=True, slots=True)
class PatternScore:
    """How a single observable metadata pattern performed, size-normalized."""

    kind: str
    pattern: str
    samples: int
    channels: int
    median_outperformance: float

    def as_line(self) -> str:
        multiplier = f"{self.median_outperformance:.2f}x"
        videos = "video" if self.samples == 1 else "videos"
        channels = "channel" if self.channels == 1 else "channels"
        return (
            f"{self.kind}:{self.pattern} -> {multiplier} "
            f"({self.samples} {videos}, {self.channels} {channels})"
        )


@dataclass(frozen=True, slots=True)
class CaptureSummary:
    """Safe operational summary; no raw provider payloads."""

    channels_requested: int
    channels_captured: int
    videos_seen: int
    videos_new: int
    failures: tuple[str, ...] = field(default=())


class CompetitorIntelligenceStore:
    """Private SQLite ledger of public competitor metadata."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        path: Path | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        requested = (
            path or self.settings.competitor_intelligence_ledger_path
        ).expanduser()
        self.requested_path = requested
        self.path = dedicated_storage_path(requested, "ledgers")
        self._prepare_database()

    def record(self, video: CompetitorVideo, *, observed_at: datetime) -> bool:
        """Upsert one video, reporting whether it had never been seen before.

        Counts are refreshed on every sighting because a video keeps earning
        after it is first captured, and its final standing is what its title has
        to be judged on. first_seen_at is preserved so the ledger still shows
        when a pattern entered the niche.
        """

        stamp = observed_at.astimezone(timezone.utc).isoformat()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT 1 FROM competitor_videos WHERE video_id = ? LIMIT 1",
                (video.video_id,),
            ).fetchone()
            connection.execute(
                """
                INSERT INTO competitor_videos (
                    video_id, channel_id, channel_title, channel_followers,
                    title, description, tags, duration_seconds, view_count,
                    like_count, comment_count, published_on,
                    width, height, fps, first_seen_at, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(video_id) DO UPDATE SET
                    channel_title = excluded.channel_title,
                    channel_followers = excluded.channel_followers,
                    title = excluded.title,
                    description = excluded.description,
                    tags = excluded.tags,
                    view_count = excluded.view_count,
                    like_count = excluded.like_count,
                    comment_count = excluded.comment_count,
                    width = excluded.width,
                    height = excluded.height,
                    fps = excluded.fps,
                    last_seen_at = excluded.last_seen_at
                """,
                (
                    video.video_id,
                    video.channel_id,
                    video.channel_title,
                    video.channel_followers,
                    video.title,
                    video.description,
                    json.dumps(list(video.tags)),
                    video.duration_seconds,
                    video.view_count,
                    video.like_count,
                    video.comment_count,
                    video.published_on,
                    video.width,
                    video.height,
                    video.fps,
                    stamp,
                    stamp,
                ),
            )
            connection.commit()
        return existing is None

    def videos(self) -> list[CompetitorVideo]:
        with self._connection() as connection:
            rows = connection.execute("SELECT * FROM competitor_videos").fetchall()
        return [_video_from_row(dict(row)) for row in rows]

    def last_captured_at(self) -> datetime | None:
        """When this ledger last saw anything, or None if it never has."""

        with self._connection() as connection:
            row = connection.execute(
                "SELECT MAX(last_seen_at) AS newest FROM competitor_videos"
            ).fetchone()
        newest = row["newest"] if row is not None else None
        if not newest:
            return None
        return datetime.fromisoformat(str(newest)).astimezone(timezone.utc)

    def is_capture_due(
        self,
        *,
        max_age_hours: float | None,
        now: datetime | None = None,
    ) -> bool:
        """Whether a scheduled capture should actually spend a fetch.

        The supervisor cycles every fifteen minutes and the niche does not, so a
        scheduled caller passes an age and gets skipped while the ledger is
        fresh. ``None`` means no guard, which is what a human typing the command
        wants: run it now, whatever the ledger says.
        """

        if max_age_hours is None:
            return True
        # A pass that captured nothing leaves no newer observation, so measuring
        # from observations alone re-runs a failing capture every cycle.
        stamps = [
            stamp
            for stamp in (self.last_captured_at(), self.last_attempted_at())
            if stamp is not None
        ]
        if not stamps:
            return True
        captured = max(stamps)
        instant = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        return instant - captured >= timedelta(hours=max_age_hours)

    def record_attempt(self, *, attempted_at: datetime) -> None:
        """Remember when a capture pass last ran, whatever it captured."""

        stamp = attempted_at.astimezone(timezone.utc).isoformat()
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO competitor_capture_state (singleton, last_attempted_at)
                VALUES (1, ?)
                ON CONFLICT(singleton) DO UPDATE SET last_attempted_at = excluded.last_attempted_at
                """,
                (stamp,),
            )
            connection.commit()

    def last_attempted_at(self) -> datetime | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT last_attempted_at FROM competitor_capture_state WHERE singleton = 1"
            ).fetchone()
        if row is None:
            return None
        return datetime.fromisoformat(str(row["last_attempted_at"])).astimezone(
            timezone.utc
        )

    def channel_counts(self) -> dict[str, int]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT channel_title, channel_id, COUNT(*) AS n
                FROM competitor_videos
                GROUP BY channel_id
                ORDER BY n DESC
                """
            ).fetchall()
        return {
            str(row["channel_title"] or row["channel_id"]): int(row["n"])
            for row in rows
        }

    def _prepare_database(self) -> None:
        ensure_dedicated_storage_directory(self.requested_path.parent, "ledgers")
        migrate_legacy_sqlite(
            self.requested_path,
            self.path,
            category="ledgers",
        )
        secure_private_file(self.path, category="ledgers")
        with self._connection() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS competitor_videos (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    video_id TEXT NOT NULL UNIQUE,
                    channel_id TEXT NOT NULL,
                    channel_title TEXT,
                    channel_followers INTEGER,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    tags TEXT NOT NULL DEFAULT '[]',
                    duration_seconds REAL,
                    view_count INTEGER NOT NULL,
                    like_count INTEGER,
                    comment_count INTEGER,
                    published_on TEXT,
                    width INTEGER,
                    height INTEGER,
                    fps REAL,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL
                )
                """
            )
            # Ledgers written before production fields were captured predate
            # these columns; they read back as null rather than blocking a load.
            columns = {
                str(row["name"])
                for row in connection.execute(
                    "PRAGMA table_info(competitor_videos)"
                ).fetchall()
            }
            for column, kind in (("width", "INTEGER"), ("height", "INTEGER"), ("fps", "REAL")):
                if column not in columns:
                    connection.execute(
                        f"ALTER TABLE competitor_videos ADD COLUMN {column} {kind}"
                    )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS competitor_channel_idx
                ON competitor_videos (channel_id, view_count DESC)
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS competitor_capture_state (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    last_attempted_at TEXT NOT NULL
                )
                """
            )

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        try:
            yield connection
        finally:
            connection.close()


class CompetitorIntelligenceService:
    """Capture competitor metadata and rank the patterns inside it."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        store: CompetitorIntelligenceStore | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.store = store or CompetitorIntelligenceStore(settings=self.settings)

    async def capture(
        self,
        *,
        channels: Sequence[str] | None = None,
        now: datetime | None = None,
    ) -> CaptureSummary:
        """Fetch each configured channel's recent videos into the ledger."""

        handles = list(
            channels
            if channels is not None
            else self.settings.competitor_intelligence_channels
        )
        observed_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        captured = 0
        seen = 0
        new = 0
        failures: list[str] = []
        for handle in handles:
            try:
                videos = await self._fetch_channel(handle)
            except Exception as exc:  # noqa: BLE001 - one channel must not end the pass
                # A renamed handle or a rate limit is normal at this cadence and
                # is reported per channel rather than discarding the whole run.
                failures.append(f"{handle}: {type(exc).__name__}")
                continue
            captured += 1
            for video in videos:
                seen += 1
                if self.store.record(video, observed_at=observed_at):
                    new += 1
        self.store.record_attempt(attempted_at=observed_at)
        return CaptureSummary(
            channels_requested=len(handles),
            channels_captured=captured,
            videos_seen=seen,
            videos_new=new,
            failures=tuple(failures),
        )

    async def audition(
        self,
        handles: Sequence[str],
        *,
        references: Sequence[str] | None = None,
    ) -> tuple[QualityBar, list[tuple[ChannelProfile, bool, tuple[str, ...]]]]:
        """Measure the reference channels, then hold each handle to that bar.

        Learning metadata patterns from channels that make a different kind of
        video teaches the wrong thing: a 100-second landscape analysis clip earns
        its views on something this pipeline does not produce. The bar is read
        off the reference channels so it describes the actual house standard
        rather than a number somebody picked.
        """

        reference_handles = list(
            references
            if references is not None
            else self.settings.competitor_quality_reference_channels
        )
        reference_profiles = [
            profile
            for handle in reference_handles
            if (profile := await self.profile_channel(handle)) is not None
        ]
        if not reference_profiles:
            raise ValueError(
                "no reference channel returned videos; a quality bar cannot be "
                "measured from nothing"
            )
        bar = QualityBar.from_references(reference_profiles)
        results = []
        for handle in handles:
            profile = await self.profile_channel(handle)
            if profile is None:
                continue
            passed, failures = bar.audition(profile)
            results.append((profile, passed, failures))
        return bar, results

    async def profile_channel(self, handle: str) -> ChannelProfile | None:
        """Measure one channel's recent shorts, or None when it publishes none."""

        try:
            videos = await self._fetch_channel(handle)
        except Exception:  # noqa: BLE001 - a dead handle is a result, not a crash
            return None
        return build_profile(handle, videos)

    def rank_patterns(self, limit: int = 20) -> list[PatternScore]:
        """Rank observable patterns by within-channel outperformance."""

        return rank_patterns(self.store.videos(), limit=limit)

    async def _fetch_channel(self, handle: str) -> list[CompetitorVideo]:
        command = self._channel_command(handle)
        process = await spawn_process(command, runtime="python")
        stdout, stderr = await communicate_with_cleanup(
            process,
            timeout_seconds=self.settings.competitor_intelligence_timeout_seconds,
            timeout_message="competitor metadata capture timed out",
        )
        if process.returncode != 0:
            raise RuntimeError(
                "competitor metadata capture failed: "
                f"{_safe_process_error(stderr or stdout)}"
            )
        if len(stdout) > MAX_COMPETITOR_OUTPUT_BYTES:
            raise ValueError("competitor metadata output exceeded its safety limit")
        return parse_competitor_output(
            stdout,
            limit=self.settings.competitor_intelligence_max_videos_per_channel,
        )

    def _channel_command(self, handle: str) -> list[str]:
        """Build a shell-free, credential-free yt-dlp metadata command."""

        normalized = handle.strip().lstrip("@")
        if not YOUTUBE_HANDLE_PATTERN.fullmatch(normalized):
            raise ValueError("competitor channel handle is invalid")
        return [
            sys.executable,
            "-m",
            "yt_dlp",
            "--ignore-config",
            "--no-plugin-dirs",
            "--no-js-runtimes",
            "--js-runtimes",
            f"node:{resolve_executable(self.settings.remotion_node_bin)}",
            "--ignore-errors",
            "--skip-download",
            "--no-warnings",
            "--no-progress",
            "--playlist-end",
            str(self.settings.competitor_intelligence_max_videos_per_channel),
            "--socket-timeout",
            "20",
            "--retries",
            "2",
            "--extractor-retries",
            "2",
            "--print",
            COMPETITOR_OUTPUT_TEMPLATE,
            "--",
            f"https://www.youtube.com/@{normalized}/shorts",
        ]


def parse_competitor_output(stdout: bytes, *, limit: int) -> list[CompetitorVideo]:
    """Parse one JSON object per line, skipping anything malformed."""

    videos: list[CompetitorVideo] = []
    for line in stdout.decode("utf-8", "replace").splitlines():
        stripped = line.strip()
        if not stripped or len(videos) >= limit:
            continue
        try:
            item = json.loads(stripped)
        except ValueError:
            continue
        if not isinstance(item, dict):
            continue
        video = _video_from_item(item)
        if video is not None:
            videos.append(video)
    return videos


def _video_from_item(item: dict[str, Any]) -> CompetitorVideo | None:
    video_id = _text(item.get("id"), 64)
    channel_id = _text(item.get("channel_id"), 64)
    title = _text(item.get("title"), 300)
    views = item.get("view_count")
    # A video with no id, channel or view count cannot be normalized or
    # deduplicated, so it is dropped rather than stored as a partial row.
    if not video_id or not channel_id or not title or not isinstance(views, int):
        return None
    raw_tags = item.get("tags")
    tags = (
        tuple(
            cleaned
            for tag in raw_tags[:60]
            if isinstance(tag, str) and (cleaned := _text(tag, 60))
        )
        if isinstance(raw_tags, list)
        else ()
    )
    return CompetitorVideo(
        video_id=video_id,
        channel_id=channel_id,
        channel_title=_text(item.get("channel"), 200) or None,
        channel_followers=_optional_int(item.get("channel_follower_count")),
        title=title,
        description=_text(item.get("description"), 5_000),
        tags=tags,
        duration_seconds=_optional_float(item.get("duration")),
        view_count=max(0, views),
        like_count=_optional_int(item.get("like_count")),
        comment_count=_optional_int(item.get("comment_count")),
        published_on=_text(item.get("upload_date"), 8) or None,
        width=_optional_int(item.get("width")),
        height=_optional_int(item.get("height")),
        fps=_optional_float(item.get("fps")),
    )


def _video_from_row(row: dict[str, Any]) -> CompetitorVideo:
    try:
        tags = tuple(json.loads(str(row.get("tags") or "[]")))
    except ValueError:
        tags = ()
    return CompetitorVideo(
        video_id=str(row["video_id"]),
        channel_id=str(row["channel_id"]),
        channel_title=row.get("channel_title"),
        channel_followers=_optional_int(row.get("channel_followers")),
        title=str(row["title"]),
        description=str(row.get("description") or ""),
        tags=tuple(str(tag) for tag in tags),
        duration_seconds=_optional_float(row.get("duration_seconds")),
        view_count=int(row["view_count"]),
        like_count=_optional_int(row.get("like_count")),
        comment_count=_optional_int(row.get("comment_count")),
        published_on=row.get("published_on"),
        width=_optional_int(row.get("width")),
        height=_optional_int(row.get("height")),
        fps=_optional_float(row.get("fps")),
    )


def title_features(title: str) -> tuple[str, ...]:
    """Describe a title by the choices its author made.

    These are the levers the optimizer actually has. Naming the shape rather
    than the words is what makes the finding transferable to a different match.
    """

    words = title.split()
    features: list[str] = []
    if _EMOJI_PATTERN.search(title):
        features.append("emoji")
    if "?" in title:
        features.append("question")
    if re.search(r"\bvs\.?\b", title, re.IGNORECASE):
        features.append("versus")
    if re.search(r"\d", title):
        features.append("number")
    if title.isupper():
        features.append("all_caps")
    features.append(
        "length_short" if len(words) <= 4
        else "length_medium" if len(words) <= 8
        else "length_long"
    )
    return tuple(features)


def rank_patterns(
    videos: Iterable[CompetitorVideo],
    *,
    limit: int = 20,
) -> list[PatternScore]:
    """Score each pattern by the median outperformance of videos carrying it.

    Outperformance is a video's views over the median views of its own channel.
    That is the whole idea: it strips out how big the channel is and leaves the
    part that can plausibly be attributed to the video's own choices. Ranking on
    raw views instead just re-discovers which channels are large.
    """

    by_channel: dict[str, list[CompetitorVideo]] = defaultdict(list)
    for video in videos:
        by_channel[video.channel_id].append(video)

    scores: dict[tuple[str, str], list[float]] = defaultdict(list)
    channels: dict[tuple[str, str], set[str]] = defaultdict(set)
    for channel_id, channel_videos in by_channel.items():
        if len(channel_videos) < MIN_CHANNEL_VIDEOS:
            continue
        median_views = statistics.median(
            video.view_count for video in channel_videos
        )
        if median_views <= 0:
            continue

        observed = {
            video.video_id: _observed_patterns(video) for video in channel_videos
        }
        coverage: dict[tuple[str, str], int] = defaultdict(int)
        for patterns in observed.values():
            for key in patterns:
                coverage[key] += 1
        ceiling = len(channel_videos) * MAX_CHANNEL_PATTERN_COVERAGE

        for video in channel_videos:
            ratio = video.view_count / median_views
            for key in observed[video.video_id]:
                if coverage[key] > ceiling:
                    continue
                scores[key].append(ratio)
                channels[key].add(channel_id)

    ranked = [
        PatternScore(
            kind=kind,
            pattern=pattern,
            samples=len(ratios),
            channels=len(channels[(kind, pattern)]),
            median_outperformance=statistics.median(ratios),
        )
        for (kind, pattern), ratios in scores.items()
        if len(ratios) >= MIN_PATTERN_SAMPLES
    ]
    ranked.sort(key=lambda score: (-score.median_outperformance, score.pattern))
    return ranked[:limit]


def build_profile(
    handle: str,
    videos: Sequence[CompetitorVideo],
) -> ChannelProfile | None:
    """Summarize a channel by the median of what it actually publishes.

    Medians rather than means throughout: one 4K upload or one viral clip should
    not describe a channel that otherwise does neither.
    """

    if not videos:
        return None

    def median_of(values: Iterable[float | None]) -> float:
        present = [float(value) for value in values if value is not None]
        return statistics.median(present) if present else 0.0

    vertical = sum(
        1
        for video in videos
        if video.height and video.width and video.height > video.width
    )
    return ChannelProfile(
        handle=handle.lstrip("@"),
        channel_title=videos[0].channel_title or handle,
        subscribers=videos[0].channel_followers or 0,
        videos=len(videos),
        median_height=median_of(video.height for video in videos),
        median_fps=median_of(video.fps for video in videos),
        median_duration=median_of(video.duration_seconds for video in videos),
        vertical_share=vertical / len(videos),
        median_views=median_of(float(video.view_count) for video in videos),
    )


def _observed_patterns(video: CompetitorVideo) -> set[tuple[str, str]]:
    """Every pattern one video carries, deduplicated across kinds."""

    return {
        *(("tag", tag.casefold()) for tag in video.tags),
        *(("hashtag", tag) for tag in video.hashtags),
        *(("title", feature) for feature in title_features(video.title)),
    }


def _text(value: object, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = _CONTROL_PATTERN.sub(" ", value).strip()
    return " ".join(cleaned.split())[:limit]


def _optional_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return max(0, int(value))


def _optional_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return max(0.0, float(value))


def _safe_process_error(payload: bytes) -> str:
    return _text(payload.decode("utf-8", "replace"), MAX_PROCESS_ERROR_CHARS)


__all__ = [
    "CaptureSummary",
    "ChannelProfile",
    "QualityBar",
    "build_profile",
    "CompetitorIntelligenceService",
    "CompetitorIntelligenceStore",
    "CompetitorVideo",
    "PatternScore",
    "parse_competitor_output",
    "rank_patterns",
    "title_features",
]
