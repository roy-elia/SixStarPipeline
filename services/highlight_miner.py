"""Deterministic local ranking of continuous highlight windows."""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from typing import Sequence

from models import (
    MAX_TARGET_RENDER_SECONDS,
    MIN_TARGET_RENDER_SECONDS,
    SOURCE_END_TOLERANCE_SECONDS,
)


TimedSample = tuple[float, float]


@dataclass(frozen=True, slots=True)
class HighlightWindow:
    """One continuous source window ranked from local media signals."""

    start_time: float
    end_time: float
    score: float
    mean_motion: float
    peak_motion: float
    mean_audio_db: float | None
    peak_audio_db: float | None
    scene_change_count: int
    payoff_score: float = 0.0
    payoff_time: float | None = None

    @property
    def duration_seconds(self) -> float:
        return self.end_time - self.start_time


class HighlightSegmentMiner:
    """Find a sustained action window with a late audio or motion payoff."""

    def __init__(
        self,
        *,
        target_duration_seconds: float,
        scan_stride_seconds: float,
        max_scene_changes: int,
    ) -> None:
        if not (
            MIN_TARGET_RENDER_SECONDS
            <= target_duration_seconds
            <= MAX_TARGET_RENDER_SECONDS
        ):
            raise ValueError(
                "highlight target duration must be between "
                f"{MIN_TARGET_RENDER_SECONDS:.0f} and "
                f"{MAX_TARGET_RENDER_SECONDS:.0f} seconds"
            )
        if scan_stride_seconds <= 0 or scan_stride_seconds > target_duration_seconds:
            raise ValueError("highlight scan stride must be positive and no longer than target")
        if max_scene_changes < 0:
            raise ValueError("maximum scene changes cannot be negative")
        self.target_duration_seconds = target_duration_seconds
        self.scan_stride_seconds = scan_stride_seconds
        self.max_scene_changes = max_scene_changes

    def best_window(
        self,
        *,
        duration_seconds: float,
        motion_samples: Sequence[TimedSample],
        audio_samples: Sequence[TimedSample],
        scene_change_times: Sequence[float] = (),
    ) -> HighlightWindow:
        """Return the strongest continuous window without modifying source media."""

        ranked = self.rank_windows(
            duration_seconds=duration_seconds,
            motion_samples=motion_samples,
            audio_samples=audio_samples,
            scene_change_times=scene_change_times,
        )
        if not ranked:
            raise ValueError("highlight miner found no scorable source window")
        return ranked[0]

    def best_non_overlapping_windows(
        self,
        *,
        duration_seconds: float,
        motion_samples: Sequence[TimedSample],
        audio_samples: Sequence[TimedSample],
        limit: int,
        scene_change_times: Sequence[float] = (),
    ) -> list[HighlightWindow]:
        """Return the strongest mutually exclusive windows in stable rank order."""

        if limit < 1:
            raise ValueError("highlight window limit must be positive")
        ranked = self.rank_windows(
            duration_seconds=duration_seconds,
            motion_samples=motion_samples,
            audio_samples=audio_samples,
            scene_change_times=scene_change_times,
        )
        if not ranked:
            return []
        selected: list[HighlightWindow] = [ranked[0]]

        if limit > 1:
            payoff_ranked = sorted(
                ranked,
                key=lambda window: (window.payoff_score, window.score),
                reverse=True,
            )
            for candidate in payoff_ranked:
                if candidate.payoff_score <= 0:
                    break
                if self._overlaps_any(candidate, selected):
                    continue
                selected.append(candidate)
                break

        for candidate in ranked:
            if len(selected) >= limit:
                break
            if self._overlaps_any(candidate, selected):
                continue
            selected.append(candidate)
        return selected

    def rank_windows(
        self,
        *,
        duration_seconds: float,
        motion_samples: Sequence[TimedSample],
        audio_samples: Sequence[TimedSample],
        scene_change_times: Sequence[float] = (),
    ) -> list[HighlightWindow]:
        """Rank bounded sliding windows using motion, continuity, and payoff."""

        if (
            duration_seconds
            < MIN_TARGET_RENDER_SECONDS - SOURCE_END_TOLERANCE_SECONDS
        ):
            return []
        window_duration = min(duration_seconds, self.target_duration_seconds)
        starts = self._candidate_starts(duration_seconds, window_duration)
        motion_values = [value for _, value in motion_samples if math.isfinite(value)]
        audio_values = [value for _, value in audio_samples if math.isfinite(value)]
        motion_floor = self._percentile(motion_values, 0.5, default=0.0)
        motion_ceiling = self._percentile(motion_values, 0.9, default=1.0)
        motion_scale = max(1.0, motion_ceiling - motion_floor)
        audio_floor = self._percentile(audio_values, 0.5, default=-45.0)
        audio_ceiling = self._percentile(audio_values, 0.9, default=-20.0)
        audio_scale = max(3.0, audio_ceiling - audio_floor)

        windows: list[HighlightWindow] = []
        for start in starts:
            end = min(duration_seconds, start + window_duration)
            window_motion = self._values_in_window(motion_samples, start, end)
            if not window_motion:
                continue
            window_audio = self._values_in_window(audio_samples, start, end)
            winsorized_motion = [min(value, motion_ceiling) for value in window_motion]
            normalized_motion = [
                self._clamp((value - motion_floor) / motion_scale)
                for value in winsorized_motion
            ]
            motion_intensity = statistics.fmean(normalized_motion)
            sustained_motion = statistics.fmean(
                value >= motion_floor + (motion_scale * 0.15)
                for value in window_motion
            )
            upper_motion = self._percentile(normalized_motion, 0.8, default=0.0)
            if scene_change_times:
                scene_changes = sum(
                    start < timestamp < end
                    for timestamp in scene_change_times
                    if math.isfinite(timestamp)
                )
            else:
                scene_changes = self.approximate_scene_change_count(window_motion)

            normalized_audio = [
                self._clamp((value - audio_floor) / audio_scale)
                for value in window_audio
            ]
            audio_excitement = self._top_quartile_mean(normalized_audio)
            payoff_score, payoff_time = self._payoff_evidence(
                start=start,
                end=end,
                motion_samples=motion_samples,
                audio_samples=audio_samples,
                motion_floor=motion_floor,
                motion_scale=motion_scale,
                audio_floor=audio_floor,
                audio_scale=audio_scale,
            )
            transition_penalty = (scene_changes * 5) + (
                max(0, scene_changes - self.max_scene_changes) * 30
            )
            score = (
                (motion_intensity * 45)
                + (sustained_motion * 20)
                + (upper_motion * 15)
                + (audio_excitement * 10)
                + (payoff_score * 10)
                - transition_penalty
            )
            windows.append(
                HighlightWindow(
                    start_time=round(start, 3),
                    end_time=round(end, 3),
                    score=round(score, 3),
                    mean_motion=round(statistics.fmean(window_motion), 3),
                    peak_motion=round(max(window_motion), 3),
                    mean_audio_db=(
                        round(statistics.fmean(window_audio), 3)
                        if window_audio
                        else None
                    ),
                    peak_audio_db=round(max(window_audio), 3) if window_audio else None,
                    scene_change_count=scene_changes,
                    payoff_score=round(payoff_score, 4),
                    payoff_time=(round(payoff_time, 3) if payoff_time is not None else None),
                )
            )

        return sorted(
            windows,
            key=lambda window: (
                window.score,
                -window.scene_change_count,
                -window.start_time,
            ),
            reverse=True,
        )

    @staticmethod
    def _overlaps_any(
        candidate: HighlightWindow,
        selected: Sequence[HighlightWindow],
    ) -> bool:
        return any(
            candidate.start_time < existing.end_time
            and candidate.end_time > existing.start_time
            for existing in selected
        )

    def _candidate_starts(
        self,
        duration_seconds: float,
        window_duration: float,
    ) -> list[float]:
        latest_start = max(0.0, duration_seconds - window_duration)
        starts = {0.0, latest_start}
        cursor = 0.0
        while cursor < latest_start:
            starts.add(min(latest_start, cursor))
            cursor += self.scan_stride_seconds
        return sorted(starts)

    @classmethod
    def _payoff_evidence(
        cls,
        *,
        start: float,
        end: float,
        motion_samples: Sequence[TimedSample],
        audio_samples: Sequence[TimedSample],
        motion_floor: float,
        motion_scale: float,
        audio_floor: float,
        audio_scale: float,
    ) -> tuple[float, float | None]:
        payoff_start = end - ((end - start) * 0.25)
        early_motion = cls._values_in_window(motion_samples, start, payoff_start)
        late_motion = cls._values_in_window(motion_samples, payoff_start, end)
        early_audio = cls._values_in_window(audio_samples, start, payoff_start)
        late_audio = cls._values_in_window(audio_samples, payoff_start, end)

        motion_lift = 0.0
        if late_motion:
            early_reference = statistics.fmean(early_motion) if early_motion else motion_floor
            motion_lift = cls._clamp((max(late_motion) - early_reference) / motion_scale)
        audio_lift = 0.0
        if late_audio:
            early_reference = statistics.fmean(early_audio) if early_audio else audio_floor
            audio_lift = cls._clamp((max(late_audio) - early_reference) / audio_scale)
        payoff_time = cls.strongest_payoff_time(
            start=start,
            end=end,
            motion_samples=motion_samples,
            audio_samples=audio_samples,
        )
        return (audio_lift if audio_samples else motion_lift), payoff_time

    @classmethod
    def strongest_payoff_time(
        cls,
        *,
        start: float,
        end: float,
        motion_samples: Sequence[TimedSample],
        audio_samples: Sequence[TimedSample],
    ) -> float | None:
        """Return the strongest late signal timestamp for focused visual sampling."""

        payoff_start = end - ((end - start) * 0.25)
        signal_samples = audio_samples if audio_samples else motion_samples
        late_samples = cls._samples_in_window(signal_samples, payoff_start, end)
        if not late_samples:
            return None
        timestamp, _value = max(late_samples, key=lambda sample: (sample[1], sample[0]))
        return timestamp

    @staticmethod
    def approximate_scene_change_count(values: Sequence[float]) -> int:
        """Count extreme one-frame changes without rewarding edits as action."""

        finite = [value for value in values if math.isfinite(value)]
        if len(finite) < 3:
            return 0
        mean = statistics.fmean(finite)
        deviation = statistics.pstdev(finite)
        threshold = max(18.0, mean + (deviation * 2.5))
        return sum(value >= threshold for value in finite)

    @staticmethod
    def _values_in_window(
        samples: Sequence[TimedSample],
        start: float,
        end: float,
    ) -> list[float]:
        return [
            value
            for timestamp, value in samples
            if start <= timestamp <= end and math.isfinite(value)
        ]

    @staticmethod
    def _samples_in_window(
        samples: Sequence[TimedSample],
        start: float,
        end: float,
    ) -> list[TimedSample]:
        return [
            (timestamp, value)
            for timestamp, value in samples
            if start <= timestamp <= end
            and math.isfinite(timestamp)
            and math.isfinite(value)
        ]

    @staticmethod
    def _percentile(values: Sequence[float], quantile: float, *, default: float) -> float:
        finite = sorted(value for value in values if math.isfinite(value))
        if not finite:
            return default
        position = (len(finite) - 1) * quantile
        lower = math.floor(position)
        upper = math.ceil(position)
        if lower == upper:
            return finite[lower]
        fraction = position - lower
        return finite[lower] + ((finite[upper] - finite[lower]) * fraction)

    @classmethod
    def _top_quartile_mean(cls, values: Sequence[float]) -> float:
        if not values:
            return 0.0
        cutoff = cls._percentile(values, 0.75, default=0.0)
        top = [value for value in values if value >= cutoff]
        return statistics.fmean(top) if top else 0.0

    @staticmethod
    def _clamp(value: float) -> float:
        return min(1.0, max(0.0, value))
