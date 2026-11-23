"""The frame rate is declared twice, in two languages, and must not drift.

`services/renderer.py` turns the quietest moment it finds into a frame number
and passes it to the composition as `markStartInFrames`; the composition then
renders that frame at its own rate. Nothing connected the two but a comment, so
halving one of them would have placed the sign-off at twice its intended
moment - late, or clamped to the end - on every video, with no test failing and
nothing in the output obviously wrong enough to notice quickly.
"""

from __future__ import annotations

import re
from pathlib import Path

from services.renderer import _RENDER_FPS

_COMPOSITION = (
    Path(__file__).resolve().parents[1] / "watermark" / "src" / "AlcarazEdit.tsx"
)


def _composition_fps() -> int:
    source = _COMPOSITION.read_text(encoding="utf-8")
    match = re.search(r"ALCARAZ_EDIT_FPS\s*=\s*(\d+)", source)
    assert match is not None, "ALCARAZ_EDIT_FPS not found in AlcarazEdit.tsx"
    return int(match.group(1))


def test_the_renderer_and_the_composition_agree_on_the_frame_rate() -> None:
    assert _composition_fps() == _RENDER_FPS, (
        "services/renderer.py:_RENDER_FPS and ALCARAZ_EDIT_FPS in "
        "watermark/src/AlcarazEdit.tsx must match: the first decides which "
        "frame the sign-off starts on, the second decides how long a frame is."
    )
