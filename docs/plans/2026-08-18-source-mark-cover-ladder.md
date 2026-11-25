---
owner: roy-elia
status: needs-review
review_note: Copied from AlcarazAttackPipeline on 2026-11-23 and still describes the Alcaraz tennis project; do not rely on it for Six Star until the owner reviews it.
last_updated: 2026-11-24
source_of_truth: local
tags: []
---
# Source Mark Cover Ladder Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Invert the source-watermark ladder so the pipeline removes another creator's mark first and covers the repair with the channel's own mark, cropping only when neither works.

**Architecture:** The inpainting adapter already measures how much of the repaired region it darkened; today it throws that number away by refusing the repair, which costs the candidate. It will instead report the measure and let the renderer decide. The renderer moves repair above crop in the ladder, derives a cover rectangle from the detected regions, and passes it to Remotion. `AlcarazEdit` anchors the channel mark to that rectangle, painting an opaque plate under it when the repair was not clean.

**Tech Stack:** Python 3.11 (pydantic v2, pytest, asyncio), TypeScript + Remotion 4 (`node --test`), ffmpeg.

---

## Decisions locked in by this plan

These came from the spec and are not re-litigated per task. Change them here before executing if any is wrong.

1. **Cover rectangle** is the union of every detected region's box, in the normalised 1080x1920 fit space detection already reports in. A moving mark is covered over its whole travelled extent, matching what the repair box already does.
2. **Cover window** runs from the earliest region `start` to the latest region `end`. When the repair is dirty the plate is on for that entire window, not just a sign-off beat.
3. **Clean repair** places the channel mark centred on the cover rectangle and keeps its current brief timing. No plate.
4. **Dirty repair** paints an opaque plate exactly over the cover rectangle for the cover window, with the channel mark centred on it.
5. **Crop is last.** It runs only when the repair is unavailable or failed outright, and keeps its existing `source_mark_max_crop_share` ceiling.
6. **A cover that is too big is not a cover.** A plate over a large share of the frame is a worse edit than a crop, so `source_mark_cover_max_share` bounds it and a cover over the bound falls through to crop.
7. **Moving the edit window onto clean footage stays tier 0.** It is strictly better than every option in the spec — no invented pixels, no crop, no forced mark position — and when it fires there is no removed mark to anchor to, so the channel mark keeps its normal placement.

---

## File structure

| File | Responsibility |
|---|---|
| `services/video_inpainting.py` | Measure repair damage; report it instead of always refusing |
| `services/renderer.py` | Ladder order, cover derivation, Remotion props |
| `config.py` | `source_mark_cover_max_share` setting |
| `watermark/src/channelMarkCover.ts` | Pure placement rule (new) |
| `watermark/src/channelMarkCover.test.ts` | Its tests (new) |
| `watermark/src/AlcarazEdit.tsx` | Render the plate and anchor the mark |
| `tests/test_video_inpainting.py` | Adapter behaviour |
| `tests/test_renderer_watermark.py` | Ladder order and cover derivation |

---

### Task 1: Report repair damage instead of always refusing it

**Files:**
- Modify: `services/video_inpainting.py:179-193` (`InpaintingOutcome`), `services/video_inpainting.py:1337-1349` (darkness branch)
- Test: `tests/test_video_inpainting.py`

- [ ] **Step 1: Write the failing test**

```python
def test_outcome_carries_the_measured_darkness() -> None:
    from services.video_inpainting import InpaintingOutcome

    outcome = InpaintingOutcome(
        applied=True,
        output_path=Path("/tmp/repaired.mp4"),
        introduced_darkness=0.31,
    )

    assert outcome.introduced_darkness == 0.31


def test_a_clean_outcome_defaults_to_no_measure() -> None:
    from services.video_inpainting import InpaintingOutcome

    outcome = InpaintingOutcome(applied=True, output_path=Path("/tmp/repaired.mp4"))

    assert outcome.introduced_darkness is None
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m pytest tests/test_video_inpainting.py -q -k "measured_darkness or no_measure"`
Expected: FAIL with `TypeError: InpaintingOutcome.__init__() got an unexpected keyword argument 'introduced_darkness'`

- [ ] **Step 3: Add the field**

In `services/video_inpainting.py`, extend the dataclass:

```python
@dataclass(frozen=True)
class InpaintingOutcome:
    """Result consumed by the renderer to choose AI output or timeline fallback."""

    applied: bool
    output_path: Path | None = None
    fallback_reason: str | None = None
    #: Share of the repaired region the fill turned darker than the source.
    #: Set only when the repair was applied over the configured damage bar,
    #: which the renderer accepts when it has a cover to put over it. None
    #: means the repair was within the bar, or was never measured.
    introduced_darkness: float | None = None
```

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv/bin/python -m pytest tests/test_video_inpainting.py -q -k "measured_darkness or no_measure"`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add services/video_inpainting.py tests/test_video_inpainting.py
git commit -m "Carry the repair's measured darkness on its outcome"
```

---

### Task 2: Let a caller tolerate a dirty repair

**Files:**
- Modify: `services/video_inpainting.py:1337-1349`, and the `process_asset` signature
- Test: `tests/test_video_inpainting.py`

The current branch raises `_InferenceFailure` when `darkness > limit`, with a comment noting the refusal costs the candidate but beats "publishing footage with a hole burned in it, which no downstream check is looking for." Once a cover exists, something *is* looking for it. The refusal stays the default so no other caller changes behaviour.

- [ ] **Step 1: Write the failing test**

```python
@pytest.mark.asyncio
async def test_a_dirty_repair_is_refused_by_default(tmp_path, monkeypatch) -> None:
    adapter, source, destination, regions = _vsr_adapter_with_darkness(
        tmp_path, monkeypatch, darkness=0.40
    )

    outcome = await adapter.process_asset(
        source, destination, regions,
        fps=30.0, duration_seconds=5.0,
        frame_width=1080, frame_height=1920,
        work_dir=tmp_path, authorization_reference="grant-1",
    )

    assert outcome.applied is False
    assert "over the" in (outcome.fallback_reason or "")


@pytest.mark.asyncio
async def test_a_dirty_repair_is_applied_when_damage_is_tolerated(
    tmp_path, monkeypatch
) -> None:
    adapter, source, destination, regions = _vsr_adapter_with_darkness(
        tmp_path, monkeypatch, darkness=0.40
    )

    outcome = await adapter.process_asset(
        source, destination, regions,
        fps=30.0, duration_seconds=5.0,
        frame_width=1080, frame_height=1920,
        work_dir=tmp_path, authorization_reference="grant-1",
        damage_tolerated=True,
    )

    assert outcome.applied is True
    assert outcome.introduced_darkness == pytest.approx(0.40)
```

Add the helper alongside them, modelled on the existing VSR fakes in this file:

```python
def _vsr_adapter_with_darkness(tmp_path, monkeypatch, *, darkness: float):
    """A VSR adapter whose composite always measures `darkness`."""

    from services import video_inpainting

    adapter = _vsr_adapter(tmp_path)  # existing helper in this module

    async def measure(*_args: object, **_kwargs: object) -> float:
        return darkness

    monkeypatch.setattr(adapter, "_measure_introduced_darkness", measure)
    source = tmp_path / "source.mp4"
    source.write_bytes(b"\x00" * 1024)
    destination = tmp_path / "repaired.mp4"
    regions = (video_inpainting.InpaintingRegion(
        start_seconds=0.0, end_seconds=5.0,
        x=820, y=1700, width=240, height=120,
    ),)
    return adapter, source, destination, regions
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m pytest tests/test_video_inpainting.py -q -k "damage_is_tolerated"`
Expected: FAIL with `TypeError: process_asset() got an unexpected keyword argument 'damage_tolerated'`

- [ ] **Step 3: Thread the flag and branch on it**

Add `damage_tolerated: bool = False` to the `process_asset` signature (and to the protocol/base class it implements, if one is declared in this module — search for `process_asset` and update every definition, not just the VSR one). Then replace the refusal branch:

```python
                darkness = await self._measure_introduced_darkness(
                    input_video, composited, regions
                )
                limit = self.settings.vsr_max_introduced_darkness
                measured: float | None = None
                if darkness > limit:
                    if not damage_tolerated:
                        # Without something over the top of it, a hole burned
                        # in the frame reaches the audience unnoticed: the
                        # post-render verifier matches the stored wordmark, and
                        # a blob is not that shape.
                        raise _InferenceFailure(
                            f"the repair left {darkness:.1%} of the region darker "
                            f"than the source, over the {limit:.1%} bar"
                        )
                    # The caller has a cover for this region, so the damage is
                    # hidden rather than shipped. Reported so it can decide.
                    measured = darkness

                output_video.parent.mkdir(parents=True, exist_ok=True)
                os.replace(composited, output_video)
                output_video.chmod(0o600)
                return InpaintingOutcome(
                    applied=True,
                    output_path=output_video,
                    introduced_darkness=measured,
                )
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/python -m pytest tests/test_video_inpainting.py tests/test_vsr_local_inpainting.py -q`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add services/video_inpainting.py tests/test_video_inpainting.py
git commit -m "Let a caller with a cover accept a repair over the damage bar"
```

---

### Task 3: Derive the cover rectangle

**Files:**
- Modify: `services/renderer.py` (add beside `frame_crop_clearing`, around line 737-800)
- Modify: `config.py` (beside `source_mark_max_crop_share`, around line 1579)
- Test: `tests/test_renderer_watermark.py`

- [ ] **Step 1: Write the failing test**

```python
def test_cover_spans_every_region_and_its_whole_window() -> None:
    from services.renderer import _WatermarkCleanupRegion, source_mark_cover

    regions = (
        _WatermarkCleanupRegion(start=1.0, end=4.0, y_position=1700,
                                x_position=820, width=200, height=100),
        _WatermarkCleanupRegion(start=3.0, end=6.0, y_position=1720,
                                x_position=860, width=200, height=100),
    )

    cover = source_mark_cover(regions, fit_width=1080, fit_height=1920,
                              max_share=0.2)

    assert (cover.x, cover.y) == (820, 1700)
    assert cover.x + cover.width == 1060
    assert cover.y + cover.height == 1820
    assert (cover.start, cover.end) == (1.0, 6.0)


def test_a_cover_larger_than_the_bound_is_refused() -> None:
    from services.renderer import _WatermarkCleanupRegion, source_mark_cover

    regions = (
        _WatermarkCleanupRegion(start=0.0, end=5.0, y_position=200,
                                x_position=100, width=880, height=1400),
    )

    assert source_mark_cover(regions, fit_width=1080, fit_height=1920,
                             max_share=0.12) is None


def test_no_regions_means_no_cover() -> None:
    from services.renderer import source_mark_cover

    assert source_mark_cover((), fit_width=1080, fit_height=1920,
                             max_share=0.12) is None
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m pytest tests/test_renderer_watermark.py -q -k "cover"`
Expected: FAIL with `ImportError: cannot import name 'source_mark_cover'`

- [ ] **Step 3: Add the setting and the function**

In `config.py`, directly after `source_mark_max_crop_share`:

```python
    source_mark_cover_max_share: float = Field(
        default=0.12,
        ge=0.0,
        le=0.5,
        description=(
            "Largest share of the frame area the channel mark may be enlarged "
            "to cover a repaired source mark. A plate bigger than this is a "
            "more visible edit than the crop it was meant to avoid, so a cover "
            "over the bound falls through to cropping. Zero disables covering."
        ),
    )
```

In `services/renderer.py`, beside `frame_crop_clearing`:

```python
@dataclass(frozen=True)
class _SourceMarkCover:
    """Where a removed mark sat, and for how long, in the 1080x1920 fit."""

    x: int
    y: int
    width: int
    height: int
    start: float
    end: float


def source_mark_cover(
    regions: "Sequence[_WatermarkCleanupRegion]",
    *,
    fit_width: int,
    fit_height: int,
    max_share: float,
) -> _SourceMarkCover | None:
    """The rectangle the channel mark must occupy to stand in for the source's.

    The union of every detected box over the union of their windows. A mark
    that travels is covered across everywhere it went, which is the same
    envelope the repair box already paints, so the cover cannot be smaller than
    the damage it is there to hide.

    ``max_share`` is of the frame's area, not one dimension: a cover is a plate
    laid on the picture, and what makes it intrusive is how much of the picture
    it takes, in either direction at once.
    """

    if not regions or fit_width <= 0 or fit_height <= 0 or max_share <= 0:
        return None

    left = min(region.x_position for region in regions)
    top = min(region.y_position for region in regions)
    right = max(region.x_position + region.width for region in regions)
    bottom = max(region.y_position + region.height for region in regions)

    width = min(right, fit_width) - max(left, 0)
    height = min(bottom, fit_height) - max(top, 0)
    if width <= 0 or height <= 0:
        return None
    if width * height > max_share * fit_width * fit_height:
        return None

    return _SourceMarkCover(
        x=max(left, 0),
        y=max(top, 0),
        width=width,
        height=height,
        start=min(region.start for region in regions),
        end=max(region.end for region in regions),
    )
```

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv/bin/python -m pytest tests/test_renderer_watermark.py -q -k "cover"`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add services/renderer.py config.py tests/test_renderer_watermark.py
git commit -m "Derive the rectangle a channel mark must fill to replace a source mark"
```

---

### Task 4: Put repair above crop in the ladder

**Files:**
- Modify: `services/renderer.py:1517-1620` (the tier ladder inside the source chain)
- Test: `tests/test_renderer_watermark.py`

The ordering today is: shift window, crop, repair. It becomes: shift window, repair (clean or covered), crop.

- [ ] **Step 1: Write the failing test**

```python
@pytest.mark.asyncio
async def test_a_detected_mark_is_repaired_before_it_is_cropped(
    tmp_path, monkeypatch
) -> None:
    """Cropping is the fallback now, not the preference."""

    service, brief = _renderer_with_detected_mark(tmp_path, monkeypatch)
    cropped: list[bool] = []
    repaired: list[bool] = []

    async def never_crop(*_args: object, **_kwargs: object):
        cropped.append(True)
        return None

    async def repair(*_args: object, **kwargs: object):
        repaired.append(True)
        return InpaintingOutcome(
            applied=True, output_path=tmp_path / "repaired.mp4"
        )

    monkeypatch.setattr(service, "_frame_out_source_mark", never_crop)
    monkeypatch.setattr(service._inpainting_adapter, "process_asset", repair)

    await service.render(brief)

    assert repaired == [True]
    assert cropped == []
```

Add the shared helper, used by this task and Task 8. It forces the ladder past tier 0 so the choice under test is repair-versus-crop:

```python
def _renderer_with_detected_mark(tmp_path, monkeypatch):
    """A renderer that always finds one mark and can never shift off it.

    Tier 0 is disabled deliberately: a run that can move its window never
    reaches the branch these tests are about.
    """

    from services.renderer import _WatermarkCleanupRegion

    service = _render_service(tmp_path)  # existing helper in this module
    brief = _brief()                     # existing helper in this module
    region = _WatermarkCleanupRegion(
        start=0.0, end=5.0, y_position=1700,
        x_position=820, width=240, height=120,
    )

    async def scan(*_args: object, **_kwargs: object):
        return (region,), None

    monkeypatch.setattr(service, "_scan_source_watermark_regions", scan)
    monkeypatch.setattr(service, "_clean_window_shift", lambda *a, **k: None)
    monkeypatch.setattr(
        service, "_source_inpainting_grant",
        lambda *a, **k: SimpleNamespace(grant_id="grant-1"),
    )
    (tmp_path / "repaired.mp4").write_bytes(b"\x00" * 1024)
    return service, brief
```

If `_render_service` and `_brief` are named differently in this file, use whatever the existing tests use to build a `VideoRenderService` and a `CreativeBrief` — do not add new fixtures.

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m pytest tests/test_renderer_watermark.py -q -k "repaired_before"`
Expected: FAIL — `cropped == [True]`, because the crop branch still runs first

- [ ] **Step 3: Reorder the ladder**

Move the `if source_regions:` crop block (currently `services/renderer.py:1546-1568`) to *below* the repair block, and gate it on the repair not having happened. The repair block passes the new flag and keeps the cover:

```python
                # Preference order: move the window (costs nothing), then
                # repair and cover what the repair could not clean, then crop.
                # Repair outranks cropping because a crop is a permanent change
                # to the framing of every frame, while a covered repair costs
                # only the rectangle the source's own mark was already using.
                source_mark_cover_region = source_mark_cover(
                    source_regions,
                    fit_width=RENDER_FIT_WIDTH,
                    fit_height=RENDER_FIT_HEIGHT,
                    max_share=self.settings.source_mark_cover_max_share,
                )
                inpainting_regions = self._source_inpainting_regions(
                    source_regions,
                    source_width=source_media.width,
                    source_height=source_media.height,
                )
                inpainting_grant = self._source_inpainting_grant(
                    brief,
                    destination_platform=destination_platform,
                )
                if source_regions and inpainting_regions and inpainting_grant is not None:
                    outcome = await self._inpainting_adapter.process_asset(
                        source_path,
                        inpainted_source_path,
                        inpainting_regions,
                        fps=source_media.fps,
                        duration_seconds=source_media.duration_seconds,
                        frame_width=source_media.width,
                        frame_height=source_media.height,
                        work_dir=work_dir,
                        authorization_reference=inpainting_grant.grant_id,
                        damage_tolerated=source_mark_cover_region is not None,
                    )
                    if outcome.applied and outcome.output_path is not None:
                        render_source_path = outcome.output_path
                        source_media = await probe_media_file(
                            render_source_path, self.settings
                        )
                        source_regions = ()
                        if outcome.introduced_darkness is None:
                            processing_notes.append(
                                "Repaired the source mark and put the channel "
                                "mark in its place."
                            )
                        else:
                            channel_mark_covers = True
                            processing_notes.append(
                                "Repaired the source mark with "
                                f"{outcome.introduced_darkness:.1%} of the region "
                                "left darker, and covered the remainder with the "
                                "channel mark."
                            )

                # Only now, with the repair unavailable or refused, is losing
                # frame worth it.
                if source_regions:
                    crop = await self._frame_out_source_mark(
                        render_source_path,
                        cropped_source_path,
                        source_regions,
                        source_width=source_media.width,
                        source_height=source_media.height,
                    )
                    if crop is not None:
                        render_source_path = cropped_source_path
                        source_media = await probe_media_file(
                            render_source_path, self.settings
                        )
                        source_regions = ()
                        source_mark_cover_region = None
                        processing_notes.append(
                            f"Framed the source mark out by cropping to "
                            f"{crop[2]}x{crop[3]}, after the repair was "
                            "unavailable."
                        )
```

Initialise `channel_mark_covers = False` and `source_mark_cover_region = None` before the ladder. Keep the existing "a creator mark was found, so the only acceptable outcome is a full-length video with the mark painted out" failure for the case where `source_regions` is still non-empty after all three tiers.

If `RENDER_FIT_WIDTH` / `RENDER_FIT_HEIGHT` are not already module constants, use the literals `1080` and `1920` — detection reports in that fit, per `_crop_clearing_source_marks`'s docstring.

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/python -m pytest tests/test_renderer_watermark.py tests/test_renderer_mock.py -q`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add services/renderer.py tests/test_renderer_watermark.py
git commit -m "Repair a source mark before resorting to cropping it out"
```

---

### Task 5: Send the cover to Remotion

**Files:**
- Modify: `services/renderer.py:3428-3465` (`_map_brief_to_props`) and its call site at `services/renderer.py:1747`
- Test: `tests/test_renderer_watermark.py`

- [ ] **Step 1: Write the failing test**

```python
def test_props_carry_the_cover_rectangle_and_its_window() -> None:
    service = _renderer(tmp_path=None)  # existing helper
    cover = _SourceMarkCover(x=820, y=1700, width=240, height=120,
                             start=1.0, end=6.0)

    props = service._map_brief_to_props(
        _brief(), "source.mp4", 1080, 1920,
        mark_start_in_frames=0, mark_anchor="bottom",
        cover=cover, cover_is_opaque=True,
    )

    assert props["channelMarkCover"] == {
        "x": 820, "y": 1700, "width": 240, "height": 120,
        "startInSeconds": 1.0, "endInSeconds": 6.0, "opaque": True,
    }


def test_props_omit_the_cover_when_there_was_no_mark() -> None:
    service = _renderer(tmp_path=None)

    props = service._map_brief_to_props(
        _brief(), "source.mp4", 1080, 1920,
        mark_start_in_frames=0, mark_anchor="bottom",
        cover=None, cover_is_opaque=False,
    )

    assert props["channelMarkCover"] is None
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m pytest tests/test_renderer_watermark.py -q -k "props_carry_the_cover or props_omit_the_cover"`
Expected: FAIL with `TypeError: _map_brief_to_props() got an unexpected keyword argument 'cover'`

- [ ] **Step 3: Add the parameters and the prop**

Add `cover: "_SourceMarkCover | None" = None` and `cover_is_opaque: bool = False` to `_map_brief_to_props`, and add to the returned dict beside `markAnchor`:

```python
            # Where the source's own mark was, so the channel mark can take its
            # place. `opaque` asks for a plate under the mark, which is what
            # makes an imperfect repair shippable instead of fatal.
            "channelMarkCover": (
                {
                    "x": cover.x,
                    "y": cover.y,
                    "width": cover.width,
                    "height": cover.height,
                    "startInSeconds": cover.start,
                    "endInSeconds": cover.end,
                    "opaque": cover_is_opaque,
                }
                if cover is not None
                else None
            ),
```

At the call site (`services/renderer.py:1747`), pass `cover=source_mark_cover_region, cover_is_opaque=channel_mark_covers`.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv/bin/python -m pytest tests/test_renderer_watermark.py -q -k "props"`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add services/renderer.py tests/test_renderer_watermark.py
git commit -m "Hand the cover rectangle to the composition as an input prop"
```

---

### Task 6: The placement rule, as a pure function

**Files:**
- Create: `watermark/src/channelMarkCover.ts`
- Create: `watermark/src/channelMarkCover.test.ts`

Kept free of React and Remotion imports, like `editTiming.ts` and `madeBySweep.ts`, so the rule can be exercised directly.

- [ ] **Step 1: Write the failing test**

```typescript
import assert from "node:assert/strict";
import test from "node:test";

import { coverPlacement, coverWindowInFrames } from "./channelMarkCover.ts";
import type { ChannelMarkCover } from "./channelMarkCover.ts";

const cover: ChannelMarkCover = {
  x: 820, y: 1700, width: 240, height: 120,
  startInSeconds: 1.0, endInSeconds: 6.0, opaque: true,
};

test("the mark is centred on the rectangle the source mark used", () => {
  const placement = coverPlacement(cover, 76);

  assert.equal(placement.left, 820);
  assert.equal(placement.width, 240);
  // 1700 + (120 - 76) / 2
  assert.equal(placement.top, 1722);
});

test("a mark taller than the rectangle is not pushed off it", () => {
  const placement = coverPlacement(cover, 200);

  assert.equal(placement.top, 1700);
});

test("the window is converted to whole frames that cover the ends", () => {
  const window = coverWindowInFrames(cover, 30);

  assert.equal(window.from, 30);
  assert.equal(window.durationInFrames, 150);
});

test("a window shorter than one frame still shows for one", () => {
  const window = coverWindowInFrames(
    { ...cover, startInSeconds: 2.0, endInSeconds: 2.001 },
    30,
  );

  assert.equal(window.durationInFrames, 1);
});
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd watermark && node --test src/channelMarkCover.test.ts`
Expected: FAIL — cannot resolve `./channelMarkCover.ts`

- [ ] **Step 3: Write the module**

```typescript
/**
 * Where the channel mark goes when it is standing in for a source mark.
 *
 * The rectangle arrives in the composition's own 1080x1920 space, because that
 * is the space the detector reports in and the renderer maps to before sending
 * it. Nothing here rescales; if that ever stops being true, the mark lands in
 * the wrong place silently, which is the same failure the crop mapping warns
 * about.
 */

export type ChannelMarkCover = {
  x: number;
  y: number;
  width: number;
  height: number;
  startInSeconds: number;
  endInSeconds: number;
  /** Whether a plate is needed under the mark to hide an imperfect repair. */
  opaque: boolean;
};

export type CoverPlacement = {
  left: number;
  top: number;
  width: number;
  height: number;
};

/**
 * Centre a mark of `markHeight` on the covered rectangle.
 *
 * A mark taller than the rectangle is pinned to its top rather than centred,
 * so it never rides up off the area it is there to hide.
 */
export const coverPlacement = (
  cover: ChannelMarkCover,
  markHeight: number,
): CoverPlacement => ({
  left: cover.x,
  top: cover.y + Math.max(0, (cover.height - markHeight) / 2),
  width: cover.width,
  height: cover.height,
});

/**
 * The cover's window in whole frames.
 *
 * Rounded outward at both ends: a plate that starts a frame late shows the
 * damage it exists to hide, and one frame of the mark outstaying the mark it
 * replaced costs nothing.
 */
export const coverWindowInFrames = (
  cover: ChannelMarkCover,
  fps: number,
): { from: number; durationInFrames: number } => {
  const from = Math.max(0, Math.floor(cover.startInSeconds * fps));
  const until = Math.ceil(cover.endInSeconds * fps);
  return { from, durationInFrames: Math.max(1, until - from) };
};
```

- [ ] **Step 4: Run tests and the type check**

Run: `cd watermark && node --test src/channelMarkCover.test.ts && npm run lint`
Expected: PASS, no type errors

- [ ] **Step 5: Commit**

```bash
git add watermark/src/channelMarkCover.ts watermark/src/channelMarkCover.test.ts
git commit -m "Add the rule placing the channel mark where a source mark was"
```

---

### Task 7: Render the cover

**Files:**
- Modify: `watermark/src/AlcarazEdit.tsx:32-44` (stale docstring), `:460-482` (the mark Sequence), and the props type

- [ ] **Step 1: Extend the props type and default**

Add to the `AlcarazEdit` props type (beside `markAnchor`) and to `DEFAULT_ALCARAZ_EDIT_PROPS`:

```typescript
  channelMarkCover: ChannelMarkCover | null;
```

```typescript
  channelMarkCover: null,
```

Import the type and helpers:

```typescript
import { coverPlacement, coverWindowInFrames } from "./channelMarkCover.ts";
import type { ChannelMarkCover } from "./channelMarkCover.ts";
```

- [ ] **Step 2: Replace the mark Sequence**

Swap the existing `<Sequence from={markStart} durationInFrames={markFrames}>` block for one that branches on the cover:

```tsx
      {channelMarkCover === null ? (
        <Sequence
          from={markStart}
          durationInFrames={markFrames}
          layout="none"
        >
          <ChannelMark
            frameScale={channelMarkFrameScale(markFrames)}
            topOffset={channelMarkTopOffset(
              topLetterboxHeight,
              ALCARAZ_EDIT_HEIGHT,
              CHANNEL_MARK_HEIGHT,
              markAnchor,
            )}
          />
        </Sequence>
      ) : (
        /* The source's mark was removed from these pixels, so ours takes the
           space rather than the letterbox bar. When the repair left something
           behind, the plate under the mark is what makes that shippable. */
        <Sequence
          {...coverWindowInFrames(channelMarkCover, ALCARAZ_EDIT_FPS)}
          layout="none"
        >
          <AbsoluteFill>
            {channelMarkCover.opaque ? (
              <div
                style={{
                  position: "absolute",
                  left: channelMarkCover.x,
                  top: channelMarkCover.y,
                  width: channelMarkCover.width,
                  height: channelMarkCover.height,
                  backgroundColor: BRAND_PLATE_COLOR,
                }}
              />
            ) : null}
            <div
              style={{
                position: "absolute",
                ...coverPlacement(channelMarkCover, CHANNEL_MARK_HEIGHT),
              }}
            >
              <ChannelMark frameScale={1} topOffset={0} />
            </div>
          </AbsoluteFill>
        </Sequence>
      )}
```

Use the existing brand background token from `watermark/src/brandPalette.ts` for `BRAND_PLATE_COLOR`; if none is exported, add one there rather than inlining a hex value, so the plate matches the rest of the channel's furniture.

- [ ] **Step 3: Correct the stale docstring**

The composition comment at `watermark/src/AlcarazEdit.tsx:47-55` claims it "leaves the video free of pipeline watermarking," which has not been true since `ChannelMark` was added. Replace that clause:

```
 * uses contain framing so horizontal footage stays readable with black bars,
 * and it signs off with the channel mark - against the letterbox bar normally,
 * or over a removed source mark when the renderer sends a cover.
```

- [ ] **Step 4: Type check and render a smoke edit**

Run: `cd watermark && npm run lint`
Expected: no errors

Run: `cd watermark && node --test src/*.test.ts`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add watermark/src/AlcarazEdit.tsx watermark/src/brandPalette.ts
git commit -m "Put the channel mark where the source mark was removed"
```

---

### Task 8: Prove the ladder end to end

**Files:**
- Test: `tests/test_renderer_integration.py`

- [ ] **Step 1: Write the failing test**

```python
@pytest.mark.asyncio
async def test_a_dirty_repair_ships_with_a_cover_instead_of_failing(
    tmp_path, monkeypatch
) -> None:
    """The case that used to cost the candidate outright."""

    service, brief = _renderer_with_detected_mark(tmp_path, monkeypatch)

    async def dirty_repair(*_args: object, **kwargs: object):
        assert kwargs["damage_tolerated"] is True
        return InpaintingOutcome(
            applied=True,
            output_path=tmp_path / "repaired.mp4",
            introduced_darkness=0.33,
        )

    monkeypatch.setattr(service._inpainting_adapter, "process_asset", dirty_repair)
    captured: dict[str, object] = {}
    monkeypatch.setattr(
        service, "_map_brief_to_props",
        lambda *a, **k: captured.update(k) or {"clips": []},
    )

    output = await service.render(brief)

    assert output.error_message is None
    assert captured["cover_is_opaque"] is True
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m pytest tests/test_renderer_integration.py -q -k "ships_with_a_cover"`
Expected: FAIL

- [ ] **Step 3: Fix whatever the ladder got wrong**

No new production code is expected here; this test exists to catch a `damage_tolerated` flag or `cover_is_opaque` value that Tasks 4 and 5 wired up inconsistently. If it fails, the defect is in one of those two tasks — fix it there.

- [ ] **Step 4: Run the affected suites**

Run: `.venv/bin/python -m pytest tests/test_renderer_watermark.py tests/test_renderer_integration.py tests/test_renderer_mock.py tests/test_video_inpainting.py tests/test_watermark_avoidance.py -q`
Expected: PASS

Do not run the full suite while a render is in flight; check with `ps aux | grep -c "[r]emotion"` first.

- [ ] **Step 5: Commit**

```bash
git add tests/test_renderer_integration.py
git commit -m "Cover the ladder's covered-repair path end to end"
```

---

## Rollout

`source_mark_cover_max_share` defaults to 0.12, so the covered path is on as soon as this merges. To stage it, set `SOURCE_MARK_COVER_MAX_SHARE=0.0` in `.env` first — that disables covering and restores the old crop-then-repair behaviour without touching code.

Watch `watermark_repair_attempts` in run state and the `revision_planned` reason mix after this lands. The expected shift is fewer crop notes and more repair notes; a rise in render failures means repairs are failing outright, which is the risk this ladder takes on and the reason the crop tier is kept rather than deleted.
