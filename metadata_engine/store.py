"""SQLite store shared by the collector, analyst, and writer."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

# YouTube resets the daily quota at midnight Pacific time.
QUOTA_TIMEZONE = ZoneInfo("America/Los_Angeles")

SCHEMA = """
CREATE TABLE IF NOT EXISTS channels (
    channel_id TEXT PRIMARY KEY,
    seed TEXT NOT NULL,
    title TEXT,
    uploads_playlist_id TEXT,
    subscriber_count INTEGER,
    resolved_at TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'seed'
);
CREATE TABLE IF NOT EXISTS videos (
    video_id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    tags_json TEXT NOT NULL,
    published_at TEXT NOT NULL,
    duration_seconds INTEGER,
    is_short INTEGER NOT NULL,
    view_count INTEGER,
    like_count INTEGER,
    comment_count INTEGER,
    first_fetched_at TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS videos_channel ON videos(channel_id);
CREATE TABLE IF NOT EXISTS video_stats (
    video_id TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    view_count INTEGER,
    like_count INTEGER,
    comment_count INTEGER,
    PRIMARY KEY (video_id, fetched_at)
);
CREATE TABLE IF NOT EXISTS quota_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    command TEXT NOT NULL,
    quota_day TEXT NOT NULL,
    method TEXT NOT NULL,
    units INTEGER NOT NULL,
    at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS quota_usage_day ON quota_usage(quota_day);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    command TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    units_used INTEGER NOT NULL DEFAULT 0,
    stopped_reason TEXT,
    summary_json TEXT
);
CREATE TABLE IF NOT EXISTS candidates (
    channel_id TEXT PRIMARY KEY,
    title TEXT,
    found_by_query TEXT NOT NULL,
    sample_video_id TEXT,
    hits INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'pending',
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS discovery_queries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    query TEXT NOT NULL,
    ran_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS uploads (
    thread_id TEXT NOT NULL,
    render_id TEXT NOT NULL,
    backend TEXT NOT NULL CHECK (backend IN ('claude', 'local', 'local_fallback')),
    writer_model TEXT,
    writer_effort TEXT,
    playbook_version TEXT,
    writer_fallback_reason TEXT,
    pipeline_fallback_reason TEXT,
    audience_segment TEXT,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    hashtags_json TEXT NOT NULL,
    tags_json TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    youtube_video_id TEXT,
    linked_at TEXT,
    PRIMARY KEY (thread_id, render_id)
);
CREATE INDEX IF NOT EXISTS uploads_video ON uploads(youtube_video_id);
CREATE TABLE IF NOT EXISTS smoke_tests (
    at TEXT NOT NULL,
    cache_read_tokens INTEGER NOT NULL
);
"""


def utc_now() -> datetime:
    return datetime.now(UTC)


def iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def parse_iso(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def quota_day(moment: datetime) -> str:
    return moment.astimezone(QUOTA_TIMEZONE).date().isoformat()


@dataclass(frozen=True)
class VideoRecord:
    video_id: str
    channel_id: str
    title: str
    description: str
    tags: tuple[str, ...]
    published_at: datetime
    duration_seconds: int | None
    is_short: bool
    view_count: int | None
    like_count: int | None
    comment_count: int | None
    fetched_at: datetime


class Store:
    """Thin wrapper over one SQLite file. Every method commits its own work."""

    def __init__(self, path: Path, *, timeout: float = 5.0) -> None:
        self.path = path
        if str(path) != ":memory:":
            path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), timeout=timeout)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        columns = {row[1] for row in self._conn.execute("PRAGMA table_info(channels)")}
        if "role" not in columns:
            self._conn.execute(
                "ALTER TABLE channels ADD COLUMN role TEXT NOT NULL DEFAULT 'seed'"
            )
        upload_columns = {row[1] for row in self._conn.execute("PRAGMA table_info(uploads)")}
        if "audience_segment" not in upload_columns:
            self._conn.execute("ALTER TABLE uploads ADD COLUMN audience_segment TEXT")
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        try:
            yield self._conn
        except BaseException:
            self._conn.rollback()
            raise
        else:
            self._conn.commit()

    # Channels -----------------------------------------------------------

    def channel_for_seed(self, seed: str) -> sqlite3.Row | None:
        return self._conn.execute(
            "SELECT * FROM channels WHERE seed = ? OR channel_id = ?", (seed, seed)
        ).fetchone()

    def upsert_channel(
        self,
        *,
        channel_id: str,
        seed: str,
        title: str | None,
        uploads_playlist_id: str | None,
        subscriber_count: int | None,
        now: datetime,
        role: str = "seed",
    ) -> None:
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO channels (channel_id, seed, title, uploads_playlist_id,
                    subscriber_count, resolved_at, role)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(channel_id) DO UPDATE SET
                    seed = excluded.seed,
                    title = excluded.title,
                    uploads_playlist_id = excluded.uploads_playlist_id,
                    subscriber_count = excluded.subscriber_count,
                    resolved_at = excluded.resolved_at,
                    role = excluded.role
                """,
                (
                    channel_id, seed, title, uploads_playlist_id, subscriber_count,
                    iso(now), role,
                ),
            )

    def set_channel_role(self, channel_id: str, role: str) -> None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE channels SET role = ? WHERE channel_id = ?", (role, channel_id)
            )

    def channel_ids(self, role: str) -> set[str]:
        return {
            row[0]
            for row in self._conn.execute(
                "SELECT channel_id FROM channels WHERE role = ?", (role,)
            )
        }

    def channel_titles(self) -> dict[str, str]:
        rows = self._conn.execute("SELECT channel_id, title FROM channels").fetchall()
        return {row["channel_id"]: row["title"] or row["channel_id"] for row in rows}

    def known_channel_ids(self) -> set[str]:
        return {
            row[0] for row in self._conn.execute("SELECT channel_id FROM channels")
        }

    # Videos -------------------------------------------------------------

    def video_published_at(self, video_ids: Iterable[str]) -> dict[str, datetime]:
        ids = list(video_ids)
        found: dict[str, datetime] = {}
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            marks = ",".join("?" for _ in chunk)
            rows = self._conn.execute(
                f"SELECT video_id, published_at FROM videos WHERE video_id IN ({marks})",
                chunk,
            ).fetchall()
            found.update({row[0]: parse_iso(row[1]) for row in rows})
        return found

    def young_video_ids(self, channel_id: str, *, since: datetime) -> list[str]:
        rows = self._conn.execute(
            "SELECT video_id FROM videos WHERE channel_id = ? AND published_at >= ?",
            (channel_id, iso(since)),
        ).fetchall()
        return [row[0] for row in rows]

    def upsert_video(self, video: VideoRecord) -> None:
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO videos VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(video_id) DO UPDATE SET
                    title = excluded.title,
                    description = excluded.description,
                    tags_json = excluded.tags_json,
                    duration_seconds = excluded.duration_seconds,
                    is_short = excluded.is_short,
                    view_count = excluded.view_count,
                    like_count = excluded.like_count,
                    comment_count = excluded.comment_count,
                    fetched_at = excluded.fetched_at
                """,
                (
                    video.video_id,
                    video.channel_id,
                    video.title,
                    video.description,
                    json.dumps(list(video.tags), ensure_ascii=False),
                    iso(video.published_at),
                    video.duration_seconds,
                    int(video.is_short),
                    video.view_count,
                    video.like_count,
                    video.comment_count,
                    iso(video.fetched_at),
                    iso(video.fetched_at),
                ),
            )
            conn.execute(
                "INSERT OR REPLACE INTO video_stats VALUES (?, ?, ?, ?, ?)",
                (
                    video.video_id,
                    iso(video.fetched_at),
                    video.view_count,
                    video.like_count,
                    video.comment_count,
                ),
            )

    def videos(self, *, role: str | None = None) -> list[VideoRecord]:
        """All videos, or only those from channels with this role."""

        if role is None:
            rows = self._conn.execute("SELECT * FROM videos").fetchall()
        else:
            rows = self._conn.execute(
                "SELECT v.* FROM videos v JOIN channels c ON c.channel_id = v.channel_id "
                "WHERE c.role = ?",
                (role,),
            ).fetchall()
        return [
            VideoRecord(
                video_id=row["video_id"],
                channel_id=row["channel_id"],
                title=row["title"],
                description=row["description"],
                tags=tuple(json.loads(row["tags_json"])),
                published_at=parse_iso(row["published_at"]),
                duration_seconds=row["duration_seconds"],
                is_short=bool(row["is_short"]),
                view_count=row["view_count"],
                like_count=row["like_count"],
                comment_count=row["comment_count"],
                fetched_at=parse_iso(row["fetched_at"]),
            )
            for row in rows
        ]

    def video_count(self) -> tuple[int, int]:
        row = self._conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(is_short), 0) FROM videos"
        ).fetchone()
        return int(row[0]), int(row[1])

    # Quota and runs -----------------------------------------------------

    def quota_used_on(self, day: str) -> int:
        row = self._conn.execute(
            "SELECT COALESCE(SUM(units), 0) FROM quota_usage WHERE quota_day = ?",
            (day,),
        ).fetchone()
        return int(row[0])

    def calls_on(self, day: str, method: str) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM quota_usage WHERE quota_day = ? AND method = ?",
            (day, method),
        ).fetchone()
        return int(row[0])

    def record_quota(
        self, *, run_id: str, command: str, method: str, units: int, now: datetime
    ) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO quota_usage (run_id, command, quota_day, method, units, at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (run_id, command, quota_day(now), method, units, iso(now)),
            )

    def start_run(self, *, run_id: str, command: str, now: datetime) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO runs (run_id, command, started_at) VALUES (?, ?, ?)",
                (run_id, command, iso(now)),
            )

    def finish_run(
        self,
        *,
        run_id: str,
        units_used: int,
        stopped_reason: str | None,
        summary: dict[str, object],
        now: datetime,
    ) -> None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE runs SET finished_at = ?, units_used = ?, stopped_reason = ?, "
                "summary_json = ? WHERE run_id = ?",
                (iso(now), units_used, stopped_reason, json.dumps(summary), run_id),
            )

    def recent_runs(self, limit: int = 10) -> list[sqlite3.Row]:
        return self._conn.execute(
            "SELECT * FROM runs ORDER BY started_at DESC LIMIT ?", (limit,)
        ).fetchall()

    # Discovery ----------------------------------------------------------

    def discovery_queries_since(self, since: datetime) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM discovery_queries WHERE ran_at >= ?", (iso(since),)
        ).fetchone()
        return int(row[0])

    def record_discovery_query(self, query: str, now: datetime) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO discovery_queries (query, ran_at) VALUES (?, ?)",
                (query, iso(now)),
            )

    def add_candidate(
        self,
        *,
        channel_id: str,
        title: str | None,
        query: str,
        sample_video_id: str | None,
        now: datetime,
    ) -> bool:
        """Insert or bump a candidate. Returns True when it is new."""

        with self._tx() as conn:
            existing = conn.execute(
                "SELECT 1 FROM candidates WHERE channel_id = ?", (channel_id,)
            ).fetchone()
            if existing:
                conn.execute(
                    "UPDATE candidates SET hits = hits + 1, last_seen_at = ? "
                    "WHERE channel_id = ?",
                    (iso(now), channel_id),
                )
                return False
            conn.execute(
                "INSERT INTO candidates (channel_id, title, found_by_query, "
                "sample_video_id, first_seen_at, last_seen_at) VALUES (?, ?, ?, ?, ?, ?)",
                (channel_id, title, query, sample_video_id, iso(now), iso(now)),
            )
            return True

    def candidates(self, status: str = "pending") -> list[sqlite3.Row]:
        return self._conn.execute(
            "SELECT * FROM candidates WHERE status = ? ORDER BY hits DESC, first_seen_at",
            (status,),
        ).fetchall()

    # Own uploads --------------------------------------------------------

    def record_upload(
        self,
        *,
        thread_id: str,
        render_id: str,
        backend: str,
        writer_model: str | None,
        writer_effort: str | None,
        playbook_version: str | None,
        writer_fallback_reason: str | None,
        pipeline_fallback_reason: str | None,
        title: str,
        description: str,
        hashtags: list[str],
        tags: list[str],
        now: datetime,
        audience_segment: str | None = None,
    ) -> None:
        """Insert or replace the metadata row for one pipeline render.

        A re-run of the optimizer for the same render replaces the row, so it
        always holds the metadata that was last produced. A video id already
        linked is kept.
        """

        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO uploads (thread_id, render_id, backend, writer_model,
                    writer_effort, playbook_version, writer_fallback_reason,
                    pipeline_fallback_reason, title, description, hashtags_json,
                    tags_json, recorded_at, audience_segment)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(thread_id, render_id) DO UPDATE SET
                    backend = excluded.backend,
                    writer_model = excluded.writer_model,
                    writer_effort = excluded.writer_effort,
                    playbook_version = excluded.playbook_version,
                    writer_fallback_reason = excluded.writer_fallback_reason,
                    pipeline_fallback_reason = excluded.pipeline_fallback_reason,
                    title = excluded.title,
                    description = excluded.description,
                    hashtags_json = excluded.hashtags_json,
                    tags_json = excluded.tags_json,
                    recorded_at = excluded.recorded_at,
                    audience_segment = excluded.audience_segment
                """,
                (
                    thread_id, render_id, backend, writer_model, writer_effort,
                    playbook_version, writer_fallback_reason, pipeline_fallback_reason,
                    title, description, json.dumps(hashtags, ensure_ascii=False),
                    json.dumps(tags, ensure_ascii=False), iso(now),
                    audience_segment,
                ),
            )

    def link_upload(
        self, *, thread_id: str, render_id: str, video_id: str, now: datetime
    ) -> bool:
        """Attach the YouTube video id. True when a row changed."""

        with self._tx() as conn:
            cursor = conn.execute(
                "UPDATE uploads SET youtube_video_id = ?, linked_at = ? "
                "WHERE thread_id = ? AND render_id = ? "
                "AND (youtube_video_id IS NULL OR youtube_video_id != ?)",
                (video_id, iso(now), thread_id, render_id, video_id),
            )
            return cursor.rowcount > 0

    def uploads(self) -> list[sqlite3.Row]:
        return self._conn.execute(
            "SELECT * FROM uploads ORDER BY recorded_at"
        ).fetchall()

    def upload_link_rows(self) -> list[sqlite3.Row]:
        """Every upload row with whether statistics exist for its video id."""

        return self._conn.execute(
            """
            SELECT u.thread_id, u.render_id, u.backend, u.recorded_at,
                   u.youtube_video_id,
                   (v.video_id IS NOT NULL AND v.view_count IS NOT NULL) AS has_stats
            FROM uploads u
            LEFT JOIN videos v ON v.video_id = u.youtube_video_id
            ORDER BY u.recorded_at
            """
        ).fetchall()

    def upload_rows_with_stats(self) -> list[sqlite3.Row]:
        """Linked uploads joined to the latest stored statistics, if any."""

        return self._conn.execute(
            """
            SELECT u.backend, u.writer_model, u.playbook_version, u.youtube_video_id,
                   u.pipeline_fallback_reason, u.audience_segment,
                   v.published_at, v.view_count, v.fetched_at
            FROM uploads u
            LEFT JOIN videos v ON v.video_id = u.youtube_video_id
            WHERE u.youtube_video_id IS NOT NULL
            """
        ).fetchall()

    # Smoke tests ----------------------------------------------------------
    # Spend is in the pipeline's ledger; this only remembers when the last
    # smoke test ran, so the next one can say whether a cache hit was due.

    def record_smoke_test(self, *, cache_read_tokens: int, now: datetime) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO smoke_tests (at, cache_read_tokens) VALUES (?, ?)",
                (iso(now), cache_read_tokens),
            )

    def last_smoke_test_at(self) -> datetime | None:
        row = self._conn.execute("SELECT MAX(at) FROM smoke_tests").fetchone()
        return parse_iso(row[0]) if row and row[0] else None
