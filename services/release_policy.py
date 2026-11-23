"""Render-SLO error budget policy for production change decisions."""

from __future__ import annotations

from typing import Any, Literal


ChangeClass = Literal[
    "feature",
    "reliability",
    "security",
    "compliance",
    "observability",
    "emergency",
]


def assess_render_change_policy(
    render_slo: dict[str, Any],
    *,
    change_class: ChangeClass,
) -> dict[str, object]:
    """Allow recovery work while stopping feature expansion during a missed SLO."""

    status = str(render_slo.get("status") or "collecting")
    allowed = not (status == "missed" and change_class == "feature")
    if not allowed:
        reason = (
            "Feature changes are frozen while the render SLO is missed; ship only "
            "reliability, security, compliance, observability, or emergency work."
        )
    elif status == "collecting":
        reason = (
            "The change is allowed, but the render SLO sample is still collecting; "
            "do not declare the renderer stable yet."
        )
    elif status == "missed":
        reason = f"{change_class.capitalize()} work is allowed to recover a missed SLO."
    else:
        reason = "The render SLO is meeting its targets."
    return {
        "allowed": allowed,
        "change_class": change_class,
        "render_slo_status": status,
        "reason": reason,
    }


__all__ = ["ChangeClass", "assess_render_change_policy"]
