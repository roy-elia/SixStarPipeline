"""How long the sign-off runs is declared twice, and must not drift.

`services/renderer.py` searches the source for the quietest window of that
length and puts the mark there; the composition then plays the mark for as long
as the mark actually is. Nothing connects them but a comment.

The failure is quiet in both directions. Too short in Python and the search
picks a calm four seconds, after which the mark plays on over whatever came
next - a rally, a crowd cut, a replay wipe. Too long and it rejects placements
that would have been fine. Neither shows up as an error; both show up as a
sign-off that keeps landing on busy footage.

The mark's length is not a number anyone chose. It is the length of
`AlcarazAttack_watermark_ALPHA.mov`, so what this pins is the two frame counts
the asset actually has, read out of the module that declares them.
"""

from __future__ import annotations

import re
from pathlib import Path

from services.renderer import _CHANNEL_MARK_SECONDS

_ASSET = (
    Path(__file__).resolve().parents[1]
    / "watermark"
    / "src"
    / "channelMarkAsset.ts"
)


def _asset_constant(name: str) -> int:
    source = _ASSET.read_text(encoding="utf-8")
    match = re.search(rf"{name}\s*=\s*(\d+)", source)
    assert match is not None, f"{name} not found in channelMarkAsset.ts"
    return int(match.group(1))


def test_the_renderer_and_the_asset_agree_on_how_long_the_mark_runs() -> None:
    frames = _asset_constant("MARK_ASSET_FRAMES")
    fps = _asset_constant("MARK_ASSET_FPS")

    assert _CHANNEL_MARK_SECONDS == frames / fps, (
        "services/renderer.py:_CHANNEL_MARK_SECONDS must equal "
        f"MARK_ASSET_FRAMES / MARK_ASSET_FPS ({frames} / {fps}) from "
        "watermark/src/channelMarkAsset.ts: the first decides how long a "
        "quiet window has to be for the mark to be placed on it, the second "
        "is how long the mark then plays for."
    )


def test_the_mark_is_a_plausible_length_for_a_sign_off() -> None:
    # A guard on the guard. Both figures above are read from one file, so a
    # re-render that halved the asset would keep them agreeing with each other
    # while the mark stopped being a sign-off - and a search window of a few
    # frames would match almost anywhere.
    assert 2.0 < _CHANNEL_MARK_SECONDS < 8.0
