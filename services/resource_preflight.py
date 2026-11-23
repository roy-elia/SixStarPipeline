"""Refuse to start expensive work this machine cannot finish.

The pipeline shares one laptop with its operator. When the box is saturated the
watermark scan overruns its budget and the render dies at the last step, after
discovery, rights, vision and the strategist have all been paid for: three
candidates were lost that way on 2026-08-17, each about twenty minutes in.

Skipping such a cycle produces no more posts. What it does is stop spending the
expensive part on an outcome that cannot succeed, and say so, which is strictly
better than discovering it twenty minutes later.

This is a floor, not a scheduler. It catches the hopeless cases - no scratch
space, a load average nothing can render through, a box on battery power whose
throttling timed out every render attempted on 2026-09-01/02 - and deliberately
leaves the marginal ones alone, because a gate strict enough to catch every
failure on a 16 GB desktop would stop the pipeline most of the day.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

_BYTES_PER_GB = 1024.0**3
_PMSET_PATH = Path("/usr/bin/pmset")
_PMSET_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True, slots=True)
class MachineResources:
    """What the box can offer the next cycle."""

    #: Free space on the volume the render will write to.
    free_disk_gb: float
    #: One-minute load average divided by the core count. On macOS this counts
    #: threads blocked in uninterruptible I/O too, which is the shape a swapping
    #: machine has, so it reads high exactly when the scan will overrun.
    load_per_core: float
    #: True on battery, False on AC, None when it cannot be known (a non-darwin
    #: host, or a pmset that is missing, failing, or unrecognizable). Unknown
    #: must never block a cycle.
    on_battery: bool | None = None


def read_battery_power(
    *,
    platform: str | None = None,
    pmset_path: Path = _PMSET_PATH,
) -> bool | None:
    """Ask pmset which power source the machine is drawing from.

    Never raises, and returns None wherever the answer cannot be known.
    """

    target_platform = sys.platform if platform is None else platform
    if target_platform != "darwin":
        return None
    try:
        completed = subprocess.run(
            [str(pmset_path), "-g", "batt"],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=_PMSET_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    output = completed.stdout.decode("utf-8", errors="replace")
    if "'Battery Power'" in output:
        return True
    if "'AC Power'" in output:
        return False
    return None


def read_machine_resources(
    path: Path,
    *,
    battery: Callable[[], bool | None] = read_battery_power,
) -> MachineResources | None:
    """Measure the box, or return None when it cannot be measured.

    Never raises: a probe that fails is not a reason to refuse a cycle.
    """

    try:
        free_bytes = shutil.disk_usage(path).free
        load_average = os.getloadavg()[0]
        cores = os.cpu_count() or 1
    except (OSError, ValueError, AttributeError):
        return None
    return MachineResources(
        free_disk_gb=round(free_bytes / _BYTES_PER_GB, 2),
        load_per_core=round(load_average / cores, 2),
        on_battery=battery(),
    )


def saturation_reason(
    resources: MachineResources | None,
    *,
    min_free_disk_gb: float,
    max_load_per_core: float,
    pause_on_battery: bool = False,
) -> str | None:
    """Return why the expensive stages should not start, or None to proceed."""

    if resources is None:
        return None
    # Disk first: it is an exact reading, while the load average is a trailing
    # mean that may already be easing by the time it is read.
    if resources.free_disk_gb < min_free_disk_gb:
        return (
            f"only {resources.free_disk_gb:.1f} GB of disk is free, under the "
            f"{min_free_disk_gb:.1f} GB a render needs for scratch space"
        )
    # Battery before load: also an exact reading, and decisive on its own -
    # every render attempted on battery on 2026-09-01/02 timed out throttled.
    # `is True` keeps the unknown state (None) failing open.
    if pause_on_battery and resources.on_battery is True:
        return (
            "the machine is on battery power, which throttles renders past "
            "their timeouts"
        )
    if resources.load_per_core > max_load_per_core:
        return (
            f"load average is {resources.load_per_core:.1f} per core, over the "
            f"{max_load_per_core:.1f} this machine can render through"
        )
    return None


__all__ = [
    "MachineResources",
    "read_battery_power",
    "read_machine_resources",
    "saturation_reason",
]
