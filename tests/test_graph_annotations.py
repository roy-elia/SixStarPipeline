"""Every annotation in graph.py must name a type the module can actually resolve.

`from __future__ import annotations` makes these strings, so a missing import
stays invisible until something calls get_type_hints - or until ruff runs in
CI, which is where `RenderedAsset` surfaced after being used in two helpers the
module never imported.
"""

from __future__ import annotations

import inspect
import typing

import graph


def test_every_annotated_function_resolves_its_own_types() -> None:
    unresolved: list[str] = []
    for name, obj in vars(graph).items():
        if not inspect.isfunction(obj) or obj.__module__ != "graph":
            continue
        try:
            typing.get_type_hints(obj)
        except Exception as exc:  # noqa: BLE001 - the failure is the finding
            unresolved.append(f"{name}: {exc.__class__.__name__}: {exc}")

    assert not unresolved, "unresolvable annotations in graph.py:\n" + "\n".join(
        unresolved
    )
