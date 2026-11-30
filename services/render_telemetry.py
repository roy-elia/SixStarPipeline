"""Bounded render-risk assessment and production outcome telemetry."""

from __future__ import annotations

import json
import math
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Literal, Mapping

from config import Settings, get_settings
from models import Platform, SourceVideoAsset
from services.checkpoint_security import (
    dedicated_storage_path,
    ensure_dedicated_storage_directory,
    migrate_legacy_sqlite,
    secure_private_file,
)


@dataclass(frozen=True, slots=True)
class RenderabilityAssessment:
    """Deterministic source risk shown before expensive rendering begins."""

    score: int
    risk: Literal["low", "medium", "high"]
    reasons: tuple[str, ...]

    def as_dict(self) -> dict[str, object]:
        return {"score": self.score, "risk": self.risk, "reasons": list(self.reasons)}


@dataclass(frozen=True, slots=True)
class RenderAccountSummary:
    """Source-account render evidence without candidate identifiers."""

    account: str
    attempts: int
    renderer_invocations: int
    successes: int
    success_rate: float
    p95_seconds: float | None


def assess_renderability(
    source: SourceVideoAsset,
    *,
    settings: Settings,
) -> RenderabilityAssessment:
    """Score only measured source properties; never infer whether content is good."""

    score = 100.0
    reasons: list[str] = []
    analysis = source.media_analysis
    if analysis is None:
        score -= 35
        reasons.append("local media analysis unavailable")
    else:
        if analysis.technical_quality_score < 75:
            penalty = min(18.0, (75.0 - analysis.technical_quality_score) * 0.6)
            score -= penalty
            reasons.append("technical quality below the preferred render tier")
        if 0 < analysis.bitrate_bps < 1_000_000:
            score -= min(14.0, (1_000_000 - analysis.bitrate_bps) / 50_000)
            reasons.append("source bitrate leaves limited encoding headroom")
        elif analysis.bitrate_bps == 0:
            score -= 5
            reasons.append("source bitrate was not reported")

        contain_scale = min(1080 / analysis.width, 1920 / analysis.height)
        if contain_scale > 1.0:
            score -= min(25.0, (contain_scale - 1.0) * 50.0)
            reasons.append(f"composition enlarges the source {contain_scale:.2f}x")

        assessment = analysis.visual_assessment
        if assessment is not None and assessment.foreign_watermark_visible:
            score -= 30
            reasons.append("vision found a foreign watermark requiring resolution")

    account = source.origin_account.strip().casefold().lstrip("@")
    if account in settings.source_watermark_cleanup_accounts:
        score -= 12
        reasons.append("account requires the source-watermark scan and avoidance ladder")

    bounded = max(0, min(100, int(round(score))))
    risk: Literal["low", "medium", "high"]
    if bounded >= 80:
        risk = "low"
    elif bounded >= 60:
        risk = "medium"
    else:
        risk = "high"
    if not reasons:
        reasons.append("source clears the preferred local render profile")
    return RenderabilityAssessment(bounded, risk, tuple(reasons[:4]))


class RenderTelemetryStore:
    """Private source-aware render outcomes used for SLOs and bounded ranking."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        path: Path | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        requested = (path or self.settings.render_telemetry_path).expanduser()
        self.requested_path = requested
        self.path = dedicated_storage_path(requested, "ledgers")
        self._prepare_database()

    def record_outcome(
        self,
        *,
        render_id: str,
        thread_id: str,
        source_platform: Platform,
        source_key: str,
        origin_account: str,
        destination_platform: Platform,
        success: bool,
        failure_kind: str | None,
        elapsed_seconds: float,
        attempts: int,
        assessment: RenderabilityAssessment,
        failure_code: str | None = None,
        phase_timings: Mapping[str, float] | None = None,
        observed_at: datetime | None = None,
    ) -> bool:
        """Insert one terminal render-node outcome exactly once."""

        if elapsed_seconds < 0:
            raise ValueError("render elapsed time cannot be negative")
        if attempts < 1:
            raise ValueError("render attempts must be positive")
        normalized_phase_timings: dict[str, float] = {}
        for name, seconds in (phase_timings or {}).items():
            if len(normalized_phase_timings) >= 12:
                raise ValueError("render phase timings exceed their bounded size")
            if not name or len(name) > 48 or not name.replace("_", "a").isalnum():
                raise ValueError("render phase names must be stable identifiers")
            duration = float(seconds)
            if not math.isfinite(duration) or duration < 0:
                raise ValueError("render phase timings must be finite and non-negative")
            normalized_phase_timings[name] = round(duration, 3)
        instant = observed_at or datetime.now(timezone.utc)
        if instant.tzinfo is None:
            raise ValueError("render telemetry timestamp must be timezone-aware")
        with self._connection() as connection:
            cutoff = instant.astimezone(timezone.utc) - timedelta(
                days=self.settings.render_telemetry_history_days
            )
            connection.execute(
                "DELETE FROM render_attempts WHERE observed_at < ?",
                (cutoff.isoformat(),),
            )
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO render_attempts (
                    render_id, thread_id, source_platform, source_key,
                    origin_account, destination_platform, success, failure_kind,
                    failure_code,
                    elapsed_seconds, attempts, renderability_score,
                    renderability_risk, phase_timings_json, observed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    render_id[:300],
                    thread_id[:200],
                    source_platform.value,
                    source_key[:600],
                    origin_account.strip().casefold().lstrip("@")[:200],
                    destination_platform.value,
                    int(success),
                    failure_kind[:64] if failure_kind else None,
                    failure_code[:64] if failure_code else None,
                    round(float(elapsed_seconds), 3),
                    attempts,
                    assessment.score,
                    assessment.risk,
                    json.dumps(
                        normalized_phase_timings,
                        sort_keys=True,
                        separators=(",", ":"),
                    ),
                    instant.astimezone(timezone.utc).isoformat(),
                ),
            )
        return cursor.rowcount == 1

    def account_reliability_scores(
        self,
        *,
        now: datetime | None = None,
    ) -> dict[str, float]:
        """Return a capped -10..10 ranking adjustment after enough evidence."""

        instant = now or datetime.now(timezone.utc)
        if instant.tzinfo is None:
            raise ValueError("render telemetry ranking requires an aware timestamp")
        cutoff = instant.astimezone(timezone.utc) - timedelta(
            days=self.settings.render_telemetry_history_days
        )
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT origin_account, COUNT(*) AS attempts, SUM(success) AS successes
                FROM render_attempts
                WHERE observed_at >= ?
                GROUP BY origin_account
                """,
                (cutoff.isoformat(),),
            ).fetchall()
        scores: dict[str, float] = {}
        minimum = self.settings.render_telemetry_min_account_attempts
        for row in rows:
            attempts = int(row["attempts"])
            if attempts < minimum:
                continue
            success_rate = int(row["successes"] or 0) / attempts
            scores[str(row["origin_account"])] = round(
                max(-10.0, min(10.0, (success_rate - 0.5) * 20.0)),
                3,
            )
        return scores

    def account_summaries(
        self,
        *,
        now: datetime | None = None,
    ) -> tuple[RenderAccountSummary, ...]:
        """Aggregate bounded source-account evidence for operator reporting."""

        instant = now or datetime.now(timezone.utc)
        if instant.tzinfo is None:
            raise ValueError("render telemetry account summary requires an aware timestamp")
        cutoff = instant.astimezone(timezone.utc) - timedelta(
            days=self.settings.render_telemetry_history_days
        )
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT origin_account, success, elapsed_seconds, attempts
                FROM render_attempts
                WHERE observed_at >= ? AND origin_account != ''
                ORDER BY origin_account, elapsed_seconds
                """,
                (cutoff.isoformat(),),
            ).fetchall()

        grouped: dict[str, list[sqlite3.Row]] = {}
        for row in rows:
            grouped.setdefault(str(row["origin_account"]), []).append(row)
        summaries: list[RenderAccountSummary] = []
        for account, account_rows in sorted(grouped.items()):
            successful_seconds = [
                float(row["elapsed_seconds"])
                for row in account_rows
                if row["success"]
            ]
            p95_seconds = None
            if successful_seconds:
                rank = max(0, math.ceil(len(successful_seconds) * 0.95) - 1)
                p95_seconds = round(successful_seconds[rank], 3)
            attempts = len(account_rows)
            summaries.append(
                RenderAccountSummary(
                    account=account,
                    attempts=attempts,
                    renderer_invocations=sum(
                        int(row["attempts"]) for row in account_rows
                    ),
                    successes=len(successful_seconds),
                    success_rate=len(successful_seconds) / attempts,
                    p95_seconds=p95_seconds,
                )
            )
        return tuple(summaries)

    def summary(self, *, now: datetime | None = None) -> dict[str, Any]:
        instant = now or datetime.now(timezone.utc)
        if instant.tzinfo is None:
            raise ValueError("render telemetry summary requires an aware timestamp")
        cutoff = instant.astimezone(timezone.utc) - timedelta(
            days=self.settings.render_telemetry_history_days
        )
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT success, elapsed_seconds, attempts, phase_timings_json
                FROM render_attempts
                WHERE observed_at >= ? ORDER BY elapsed_seconds
                """,
                (cutoff.isoformat(),),
            ).fetchall()
        attempts = len(rows)
        renderer_invocations = sum(int(row["attempts"]) for row in rows)
        successes = [float(row["elapsed_seconds"]) for row in rows if row["success"]]
        success_rate = len(successes) / attempts if attempts else None
        p95_seconds = None
        if successes:
            rank = max(0, math.ceil(len(successes) * 0.95) - 1)
            p95_seconds = round(successes[rank], 3)
        phase_seconds: dict[str, list[float]] = {}
        for row in rows:
            if not row["success"]:
                continue
            try:
                timings = json.loads(str(row["phase_timings_json"] or "{}"))
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(timings, dict):
                continue
            for phase, seconds in timings.items():
                if isinstance(phase, str) and isinstance(seconds, (int, float)):
                    phase_seconds.setdefault(phase, []).append(float(seconds))
        phase_p95_seconds: dict[str, float] = {}
        for phase, durations in sorted(phase_seconds.items()):
            durations.sort()
            rank = max(0, math.ceil(len(durations) * 0.95) - 1)
            phase_p95_seconds[phase] = round(durations[rank], 3)
        slowest_phase = (
            max(phase_p95_seconds, key=phase_p95_seconds.get)
            if phase_p95_seconds
            else None
        )
        success_target_met = (
            success_rate >= self.settings.render_success_target
            if success_rate is not None
            else None
        )
        p95_target_met = (
            p95_seconds <= self.settings.render_p95_target_seconds
            if p95_seconds is not None
            else None
        )
        minimum_attempts = self.settings.render_slo_minimum_attempts
        status: Literal["collecting", "meeting", "missed"]
        if attempts < minimum_attempts:
            status = "collecting"
        elif success_target_met is True and p95_target_met is True:
            status = "meeting"
        else:
            status = "missed"
        return {
            "window_days": self.settings.render_telemetry_history_days,
            "attempts": attempts,
            "minimum_attempts": minimum_attempts,
            "status": status,
            "renderer_invocations": renderer_invocations,
            "retries": max(0, renderer_invocations - attempts),
            "successes": len(successes),
            "success_rate": success_rate,
            "success_target": self.settings.render_success_target,
            "success_target_met": success_target_met,
            "p95_seconds": p95_seconds,
            "p95_target_seconds": self.settings.render_p95_target_seconds,
            "p95_target_met": p95_target_met,
            "phase_p95_seconds": phase_p95_seconds,
            "slowest_phase": slowest_phase,
        }

    def _prepare_database(self) -> None:
        ensure_dedicated_storage_directory(self.requested_path.parent, "ledgers")
        migrate_legacy_sqlite(self.requested_path, self.path, category="ledgers")
        secure_private_file(self.path, category="ledgers")
        with self._connection() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS render_attempts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    render_id TEXT NOT NULL UNIQUE,
                    thread_id TEXT NOT NULL,
                    source_platform TEXT NOT NULL,
                    source_key TEXT NOT NULL,
                    origin_account TEXT NOT NULL,
                    destination_platform TEXT NOT NULL,
                    success INTEGER NOT NULL CHECK (success IN (0, 1)),
                    failure_kind TEXT,
                    failure_code TEXT,
                    elapsed_seconds REAL NOT NULL CHECK (elapsed_seconds >= 0),
                    attempts INTEGER NOT NULL CHECK (attempts >= 1),
                    renderability_score INTEGER NOT NULL CHECK (
                        renderability_score BETWEEN 0 AND 100
                    ),
                    renderability_risk TEXT NOT NULL CHECK (
                        renderability_risk IN ('low', 'medium', 'high')
                    ),
                    phase_timings_json TEXT NOT NULL DEFAULT '{}',
                    observed_at TEXT NOT NULL
                )
                """
            )
            columns = {
                str(row["name"])
                for row in connection.execute(
                    "PRAGMA table_info(render_attempts)"
                ).fetchall()
            }
            if "phase_timings_json" not in columns:
                connection.execute(
                    "ALTER TABLE render_attempts ADD COLUMN "
                    "phase_timings_json TEXT NOT NULL DEFAULT '{}'"
                )
            if "failure_code" not in columns:
                connection.execute(
                    "ALTER TABLE render_attempts ADD COLUMN failure_code TEXT"
                )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS render_attempt_account_time_idx
                ON render_attempts (origin_account, observed_at DESC)
                """
            )

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        self._tighten_sidecar_permissions()
        connection = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 30000")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = FULL")
        try:
            yield connection
        finally:
            connection.close()
            self._tighten_sidecar_permissions()

    def _tighten_sidecar_permissions(self) -> None:
        secure_private_file(self.path, category="ledgers")
        for suffix in ("-wal", "-shm"):
            secure_private_file(Path(f"{self.path}{suffix}"), category="ledgers")


__all__ = [
    "RenderAccountSummary",
    "RenderTelemetryStore",
    "RenderabilityAssessment",
    "assess_renderability",
]
