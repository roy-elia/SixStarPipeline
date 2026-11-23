"""A cycle the machine cannot finish is better skipped than spent.

The expensive stages run 20+ minutes and die at the last step when the box is
saturated: three renders were lost that way on 2026-08-17, each after discovery,
rights, vision and the strategist had already been paid for.
"""

from __future__ import annotations

from pathlib import Path

from services.resource_preflight import (
    MachineResources,
    read_battery_power,
    read_machine_resources,
    saturation_reason,
)


def test_a_healthy_machine_is_not_saturated() -> None:
    resources = MachineResources(free_disk_gb=60.0, load_per_core=0.8)

    assert (
        saturation_reason(resources, min_free_disk_gb=4.0, max_load_per_core=4.0)
        is None
    )


def test_a_nearly_full_disk_is_saturation() -> None:
    """Remotion and ffmpeg both need scratch space; without it the render dies."""

    resources = MachineResources(free_disk_gb=1.2, load_per_core=0.5)

    reason = saturation_reason(
        resources, min_free_disk_gb=4.0, max_load_per_core=4.0
    )

    assert reason is not None
    assert "disk" in reason
    assert "1.2" in reason


def test_a_saturated_processor_is_saturation() -> None:
    """The watermark scan has 3.9x headroom idle; a 4x slowdown erases it."""

    resources = MachineResources(free_disk_gb=60.0, load_per_core=5.5)

    reason = saturation_reason(
        resources, min_free_disk_gb=4.0, max_load_per_core=4.0
    )

    assert reason is not None
    assert "load" in reason


def test_disk_is_reported_before_load_when_both_are_bad() -> None:
    """Disk is unambiguous; load is a moving average that may already be easing."""

    resources = MachineResources(free_disk_gb=0.5, load_per_core=9.0)

    reason = saturation_reason(
        resources, min_free_disk_gb=4.0, max_load_per_core=4.0
    )

    assert reason is not None and "disk" in reason


def test_an_unmeasurable_machine_never_blocks_a_cycle() -> None:
    """Refusing to work because a probe failed would be worse than the problem."""

    assert (
        saturation_reason(None, min_free_disk_gb=4.0, max_load_per_core=4.0) is None
    )


def test_battery_power_is_saturation_when_the_pause_is_enabled() -> None:
    """Every render attempted on battery on 2026-09-01/02 timed out throttled."""

    resources = MachineResources(
        free_disk_gb=60.0, load_per_core=0.8, on_battery=True
    )

    reason = saturation_reason(
        resources,
        min_free_disk_gb=4.0,
        max_load_per_core=4.0,
        pause_on_battery=True,
    )

    assert reason is not None
    assert "battery" in reason


def test_battery_power_is_ignored_when_the_pause_is_disabled() -> None:
    """An operator running unplugged on purpose has said so in Settings."""

    resources = MachineResources(
        free_disk_gb=60.0, load_per_core=0.8, on_battery=True
    )

    assert (
        saturation_reason(
            resources,
            min_free_disk_gb=4.0,
            max_load_per_core=4.0,
            pause_on_battery=False,
        )
        is None
    )


def test_ac_power_is_not_saturation() -> None:
    resources = MachineResources(
        free_disk_gb=60.0, load_per_core=0.8, on_battery=False
    )

    assert (
        saturation_reason(
            resources,
            min_free_disk_gb=4.0,
            max_load_per_core=4.0,
            pause_on_battery=True,
        )
        is None
    )


def test_an_unknown_battery_state_never_blocks_a_cycle() -> None:
    """A pmset that is missing or unreadable must fail open, not pause."""

    resources = MachineResources(
        free_disk_gb=60.0, load_per_core=0.8, on_battery=None
    )

    assert (
        saturation_reason(
            resources,
            min_free_disk_gb=4.0,
            max_load_per_core=4.0,
            pause_on_battery=True,
        )
        is None
    )


def test_disk_is_reported_before_battery_when_both_are_bad() -> None:
    """Plugging the machine in does not create scratch space."""

    resources = MachineResources(
        free_disk_gb=0.5, load_per_core=0.8, on_battery=True
    )

    reason = saturation_reason(
        resources,
        min_free_disk_gb=4.0,
        max_load_per_core=4.0,
        pause_on_battery=True,
    )

    assert reason is not None and "disk" in reason


def test_battery_is_reported_before_load_when_both_are_bad() -> None:
    """Battery is an exact reading; load is a mean that may already be easing."""

    resources = MachineResources(
        free_disk_gb=60.0, load_per_core=9.0, on_battery=True
    )

    reason = saturation_reason(
        resources,
        min_free_disk_gb=4.0,
        max_load_per_core=4.0,
        pause_on_battery=True,
    )

    assert reason is not None and "battery" in reason


def _fake_pmset(tmp_path: Path, script: str) -> Path:
    binary = tmp_path / "pmset"
    binary.write_text(script)
    binary.chmod(0o755)
    return binary


def test_pmset_drawing_from_battery_reads_as_battery_power(tmp_path: Path) -> None:
    binary = _fake_pmset(
        tmp_path, "#!/bin/sh\necho \"Now drawing from 'Battery Power'\"\n"
    )

    assert read_battery_power(platform="darwin", pmset_path=binary) is True


def test_pmset_drawing_from_ac_reads_as_ac_power(tmp_path: Path) -> None:
    binary = _fake_pmset(
        tmp_path, "#!/bin/sh\necho \"Now drawing from 'AC Power'\"\n"
    )

    assert read_battery_power(platform="darwin", pmset_path=binary) is False


def test_a_missing_pmset_reads_as_unknown(tmp_path: Path) -> None:
    """A box without pmset must never lose cycles over it."""

    absent = tmp_path / "absent-pmset"

    assert read_battery_power(platform="darwin", pmset_path=absent) is None


def test_a_failing_pmset_reads_as_unknown(tmp_path: Path) -> None:
    binary = _fake_pmset(tmp_path, "#!/bin/sh\nexit 3\n")

    assert read_battery_power(platform="darwin", pmset_path=binary) is None


def test_unrecognized_pmset_output_reads_as_unknown(tmp_path: Path) -> None:
    binary = _fake_pmset(tmp_path, "#!/bin/sh\necho 'no power source line'\n")

    assert read_battery_power(platform="darwin", pmset_path=binary) is None


def test_non_darwin_hosts_read_as_unknown(tmp_path: Path) -> None:
    """Only macOS has pmset; everywhere else the gate must stay out of the way."""

    binary = _fake_pmset(
        tmp_path, "#!/bin/sh\necho \"Now drawing from 'Battery Power'\"\n"
    )

    assert read_battery_power(platform="linux", pmset_path=binary) is None


def test_reading_the_machine_records_the_injected_battery_state(
    tmp_path: Path,
) -> None:
    resources = read_machine_resources(tmp_path, battery=lambda: True)

    assert resources is not None
    assert resources.on_battery is True


def test_reading_a_real_machine_returns_plausible_numbers(tmp_path: Path) -> None:
    resources = read_machine_resources(tmp_path)

    assert resources is not None
    assert resources.free_disk_gb > 0
    assert resources.load_per_core >= 0


def test_reading_an_absent_path_does_not_raise() -> None:
    """A misconfigured runs dir must not become a crash in the pre-gate."""

    assert read_machine_resources(Path("/nonexistent-volume-xyz")) is None
