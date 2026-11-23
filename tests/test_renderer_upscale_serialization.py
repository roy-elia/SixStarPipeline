"""The upscale must not run while another route is rendering.

The rescue is a ~12 minute Real-ESRGAN pass on the same 16GB box the renderer
runs on. It used to sit outside `_remotion_lock`, which is taken only around
the Remotion invocation, so one route could be upscaling while the other held
the lock and rendered. Remotion's timeout is measured on the Remotion call
alone, so the rescue never blew its own budget - it blew the *other* route's,
and the render that died was the one doing no expensive work at all.

Asserted structurally because the property is lexical: no unit test observes
two pipeline processes contending, and a comment saying "hold the lock here"
is exactly what was there before.
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

import services.renderer as renderer_module

_SOURCE = Path(inspect.getsourcefile(renderer_module) or "").read_text(
    encoding="utf-8"
)
_TREE = ast.parse(_SOURCE)


def _render_video() -> ast.AsyncFunctionDef:
    for node in ast.walk(_TREE):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "render_video":
            return node
    raise AssertionError("render_video not found in services/renderer.py")


def _scan_source_watermark_regions() -> ast.AsyncFunctionDef:
    for node in ast.walk(_TREE):
        if (
            isinstance(node, ast.AsyncFunctionDef)
            and node.name == "_scan_source_watermark_regions"
        ):
            return node
    raise AssertionError("_scan_source_watermark_regions not found")


def _is_remotion_lock(item: ast.withitem) -> bool:
    call = item.context_expr
    return (
        isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr == "_remotion_lock"
    )


def _lock_line_ranges(function: ast.AST) -> list[range]:
    ranges: list[range] = []
    for node in ast.walk(function):
        if isinstance(node, ast.AsyncWith) and any(
            _is_remotion_lock(item) for item in node.items
        ):
            ranges.append(range(node.lineno, (node.end_lineno or node.lineno) + 1))
    return ranges


def _call_lines(function: ast.AST, attr: str) -> list[int]:
    return [
        node.lineno
        for node in ast.walk(function)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == attr
    ]


def _rescue_call_lines(function: ast.AST) -> list[int]:
    return _call_lines(function, "rescue")


def test_the_watermark_scan_runs_inside_the_render_lock() -> None:
    """The largest single cause of lost renders, and it ran unserialized.

    `_scan_source_watermark_regions` is an ffmpeg per-pixel mask pass over the
    whole frame on a 120s budget, and it is the *first* expensive step - it ran
    before the lock was taken at all. Two routes reaching it together each blew
    the budget: 11 of 24 render failures to date are this scan timing out,
    against 8 for the Remotion render everyone assumed was the problem.

    Measured on 2026-08-17: two threads overlapping 10:30-10:42, both scanning
    at once, both timing out, twice each.
    """

    render_function = _render_video()
    scan_lines = _call_lines(render_function, "_scan_source_watermark_regions")
    assert scan_lines, "no watermark scan call found inside render_video"

    function = _scan_source_watermark_regions()
    expensive_scan_lines = _call_lines(function, "_run_source_watermark_scan")
    lock_ranges = _lock_line_ranges(function)
    assert lock_ranges, "the watermark scan takes no _remotion_lock at all"

    for line in expensive_scan_lines:
        assert any(line in span for span in lock_ranges), (
            f"the expensive watermark scan at services/renderer.py:{line} runs outside "
            "_remotion_lock, so two routes can blow its budget at each other"
        )


def test_the_upscale_runs_inside_the_render_lock() -> None:
    function = _render_video()
    rescue_lines = _rescue_call_lines(function)
    assert rescue_lines, "no upscale rescue call found inside render_video"

    lock_ranges = _lock_line_ranges(function)
    assert lock_ranges, "render_video takes no _remotion_lock at all"

    for line in rescue_lines:
        assert any(line in span for span in lock_ranges), (
            f"the upscale at services/renderer.py:{line} runs outside "
            "_remotion_lock, so it can starve another route's render"
        )


def test_the_remotion_invocation_is_still_serialized() -> None:
    """Widening the lock must not accidentally drop what it already covered."""

    function = _render_video()
    lock_ranges = _lock_line_ranges(function)
    invoke_lines = [
        node.lineno
        for node in ast.walk(function)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "_invoke_remotion"
    ]
    assert invoke_lines, "no _invoke_remotion call found inside render_video"
    for line in invoke_lines:
        assert any(line in span for span in lock_ranges), (
            f"_invoke_remotion at services/renderer.py:{line} is no longer "
            "inside _remotion_lock"
        )


def test_the_source_repair_runs_inside_the_render_lock() -> None:
    """The same argument as the upscale, and by now a larger pass than it.

    A clean-plate repair is roughly 12 minutes of every core on this box,
    measured end to end on a five-second mark at 60fps. Unlocked it does not
    overrun its own budget - the adapter has its own timeout - it overruns the
    other route's Remotion clock, and the render that dies is the one doing no
    expensive work.
    """

    function = _render_video()
    repair_lines = _call_lines(function, "process_asset")
    assert repair_lines, "no inpainting process_asset call found inside render_video"

    lock_ranges = _lock_line_ranges(function)
    assert lock_ranges, "render_video takes no _remotion_lock at all"

    for line in repair_lines:
        assert any(line in span for span in lock_ranges), (
            f"the source repair at services/renderer.py:{line} runs outside "
            "_remotion_lock, so it can starve another route's render"
        )


def _plain_call_lines(function: ast.AST, name: str) -> list[int]:
    """Calls to a module-level function, which `_call_lines` cannot see.

    `_call_lines` matches `self.foo()`. `probe_media_file` is imported and called
    bare, so looking for it as an attribute finds nothing and any assertion built
    on it passes without testing anything.
    """

    return [
        node.lineno
        for node in ast.walk(function)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == name
    ]


def test_the_cheap_source_steps_stay_outside_the_lock() -> None:
    """Widening the lock step by step must not end up serialising everything.

    The lock exists to keep two routes from running heavy passes at once. Taking
    it around the download and the probes as well would make one route's whole
    source chain block the other's, turning a contention guard into a queue.
    """

    function = _render_video()
    lock_ranges = _lock_line_ranges(function)

    cheap = {
        "download_source_video": _call_lines(function, "download_source_video"),
        "probe_media_file": _plain_call_lines(function, "probe_media_file"),
    }
    for name, lines in cheap.items():
        # Guarded, so a rename turns this into a failure rather than into a test
        # that quietly asserts nothing.
        assert lines, f"no {name} call found inside render_video"
        for line in lines:
            assert not any(line in span for span in lock_ranges), (
                f"{name} at services/renderer.py:{line} is inside _remotion_lock; "
                "only the expensive passes belong there"
            )
