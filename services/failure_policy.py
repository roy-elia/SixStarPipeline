"""Stable operational failure codes and bounded retry decisions."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class FailurePolicy:
    code: str
    category: str
    retry_same_work: bool
    retry_after_seconds: int | None
    operator_action: str | None = None


def render_failure_policy(
    *,
    failure_kind: str | None,
    message: str | None,
    source_mark_unrepairable: bool = False,
) -> FailurePolicy:
    """Classify a renderer failure without depending on provider prose upstream."""

    detail = (message or "").casefold()
    if source_mark_unrepairable or failure_kind == "watermark_removal":
        return FailurePolicy(
            "watermark_unrepairable",
            "quality_rejection",
            False,
            None,
        )
    if any(
        marker in detail
        for marker in (
            "module not found",
            "can't resolve",
            "cannot find package",
            "err_module_not_found",
        )
    ):
        return FailurePolicy(
            "renderer_dependency_missing",
            "dependency_failure",
            False,
            None,
            "synchronize the locked Remotion runtime",
        )
    if "no space left on device" in detail or "enospc" in detail:
        return FailurePolicy(
            "renderer_storage_exhausted",
            "resource_failure",
            False,
            None,
            "free renderer storage and verify the runtime",
        )
    if failure_kind == "source_access":
        return FailurePolicy("source_access_failed", "source_failure", False, None)
    if failure_kind == "source_processing":
        return FailurePolicy("source_processing_failed", "source_failure", False, None)
    if failure_kind == "output_validation":
        return FailurePolicy(
            "render_output_rejected",
            "quality_rejection",
            False,
            None,
        )
    if any(
        marker in detail
        for marker in (
            "timeout",
            "timed out",
            "exceeded",
        )
    ):
        return FailurePolicy(
            "renderer_timeout",
            "provider_outage",
            True,
            60,
        )
    if any(
        marker in detail
        for marker in (
            "connection refused",
            "econnrefused",
            "service unavailable",
            "status 429",
            "status 502",
            "status 503",
            "status 504",
        )
    ):
        return FailurePolicy(
            "renderer_provider_unavailable",
            "provider_outage",
            True,
            120,
        )
    if not detail:
        return FailurePolicy(
            "renderer_output_missing",
            "renderer_failure",
            True,
            30,
        )
    return FailurePolicy(
        "renderer_transient_failure",
        "renderer_failure",
        True,
        30,
    )


def scheduler_retry_delay(
    failure_code: str | None,
    *,
    base_seconds: float,
    maximum_seconds: float,
) -> float:
    """Choose a bounded cycle delay for a stable terminal failure code."""

    if base_seconds <= 0 or maximum_seconds < base_seconds:
        raise ValueError("scheduler retry bounds are invalid")
    if failure_code in {
        "renderer_dependency_missing",
        "renderer_storage_exhausted",
    }:
        return maximum_seconds
    if failure_code in {
        "renderer_timeout",
        "renderer_provider_unavailable",
        "renderer_transient_failure",
    }:
        return min(maximum_seconds, base_seconds * 2)
    return base_seconds


__all__ = ["FailurePolicy", "render_failure_policy", "scheduler_retry_delay"]
