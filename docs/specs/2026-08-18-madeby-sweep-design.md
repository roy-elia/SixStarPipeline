---
owner: roy-elia
status: needs-review
review_note: Copied from AlcarazAttackPipeline on 2026-11-23 and still describes the Alcaraz tennis project; do not rely on it for Six Star until the owner reviews it.
last_updated: 2026-11-24
source_of_truth: local
tags: []
---
# Sign-off tag: bar-sweep rebuild

> Note: examples in this document come from the tennis version (AlcarazAttackPipeline) that Six Star was adapted from.

Rebuild the `AlcarazMadeBy` sign-off so it reads like the mark on `@example_creator_d`,
the channel's strongest-performing discovery source, and carries the Alcaraz
Attack fire ramp instead of the current chrome.

## Why the current tag misses

Three separate causes, only one of which is styling.

**It plays at 1.6x its authored speed.** The animation is written as a
195-frame timeline, but `channelMarkFrameScale` fits it into a four-second
window: at 30fps that is `195 / 120 = 1.625`. Nothing in a published video has
ever shown the tag at the speed it was designed for.

**Its mechanic is different.** The current tag pins a cursor at the left and
scrambles glyphs in place. `@example_creator_d` moves the bar, and the bar's return trip
is what changes the letters.

**Its lockup is loose.** Line gap and `MADE BY` size are both off the
reference by roughly 2x in opposite directions.

## Reference measurements

Taken from `runs/19ade837e7e1402c9321815ad9cc8687/remotion-2e65c287480e/source.mp4`,
a cached `@example_creator_d` clip, cross-checked against the removal footprint in
`runs/watermark-templates/example_creator_d.wmtemplate.preview.png`. All figures in
1080x1920 canvas pixels.

| | `@example_creator_d` | current | target |
| --- | --- | --- | --- |
| Name cap height | 24 | ~27 | 24 |
| `MADE BY` cap height | 13 | ~9 | dropped |
| Line gap | 5 | ~12 | n/a |
| Lockup height | 42 | ~55 | ~41 (bar) |
| Lockup width | 186 | 367 | ~335 |
| Duration | 3.6s | 6.5s authored / 4.0s shown | 4.0s |

Two figures are deliberately not matched.

**Width.** `EXAMPLE_CREATOR_D` is six characters and `@ALCARAZATTACK` is fourteen;
matching 186px would drive the cap height to about 10px. Cap height is the
property that carries "same size" to a viewer, so cap height is what gets
matched and the width follows from the handle.

**The overline.** The reference stacks `MADE BY` above its handle. This build
drops it and shows the handle alone. With a fourteen-character handle the
second line would sit as a small caption over a much wider block rather than
the balanced two-line lockup it forms over `EXAMPLE_CREATOR_D`, and the handle is the only
thing that has to land.

## Timeline

Authored at 120 frames against a 30fps timeline, so `channelMarkFrameScale`
returns exactly 1.0 for the four-second window and the tag plays at the speed
it is written at. Phase boundaries are the reference proportions scaled to 120.

| Phase | Frames | Behaviour |
| --- | --- | --- |
| Bar in | 0–8 | Bar fades in alone at the left of the name box |
| Type out | 8–47 | Cursor advances left to right; each passed slot reveals its letter in **fire gradient**, solid |
| Hold right | 47–57 | Cursor parked past the last letter, blinking |
| Sweep back | 57–94 | Cursor retreats right to left; each passed slot converts to **white outline** |
| Hold | 94–107 | Bar parked left, handle fully outlined |
| Erase | 107–120 | Slots clear left to right, collapsing toward the right edge; the bar clears with the first slot |

The cursor position is a single continuous function of frame. Letter state is
derived from it rather than tracked separately, so the bar and the letters can
never disagree about how far the sweep has got.

## Visual treatment

**Font.** Chakra Petch 700 italic, replacing Saira 900 italic. Squared
techno letterforms with true italics, closest available match to the
reference's face. Its caps are exactly 0.70 em (`sCapHeight` 700 over
`unitsPerEm` 1000), so a 24px cap is a 34.29px font, and `@ALCARAZATTACK`
sums to 9.022 em — a 309px name and a ~335px lockup. Those figures come from
the font's own metrics and still get confirmed against a render.

**Fill states.** Each slot is in exactly one of three states:

- `hidden` — before the cursor reaches it on the way out, or after erase
- `solid` — filled with the brand ramp
  `#FFEFB0 -> #FFD978 20% -> #F5A623 50% -> #FF6A00 84% -> #E8341C 100%`,
  the same gradient as the cinematic intro title, over a `#7A1500` extrude
- `outline` — transparent fill, white `-webkit-text-stroke`

**Bar.** Fire ramp top to bottom, warm outer glow. Measured off the reference
rather than estimated: 0.375x cap height wide, standing 1.7x cap height tall,
with 1.36x cap height of gutter before the first letter.

The height needs its reasoning written down or it will look wrong later. The
reference's bar is 71px of core against a 42px two-line lockup — 1.69x the
thing it brackets, not 1.69x its cap height. This build's lockup is one 24px
line, so the same *relationship* gives ~41px here. Copying the absolute 71px
instead would tower over a single line.

Solid while moving, blinking while parked.

**Legibility.** Both fill states keep a dark contact edge and an offset drop
shadow. Outlined type over a sunlit hard court is the weakest case in the whole
design and is the specific thing the verification step exists to catch.

## Module structure

`madeByDecode.ts` is replaced by `madeBySweep.ts`, keeping the existing
separation: pure timing logic with no React or Remotion imports, rendered by a
component that owns no timing decisions.

```
cursorAt(frame, n): number       -- bar position in slot units, 0..n
slotAt(i, n, frame): SlotState   -- { fill: "hidden"|"solid"|"outline", opacity }
barOpacityAt(frame): number      -- fade in, blink while parked, clear on erase
```

The bar's on-screen x is `cursorAt` multiplied by the measured slot advance,
so there is one source of truth for where the sweep has got to.

The injected `RandomFn` disappears. The animation is deterministic by
construction now, so the seam that existed to make randomness testable is dead
weight.

`AlcarazMadeBy.tsx` keeps its public shape — `name`, `fontSize`, `frameScale`,
`overFootage` — so `AlcarazEdit` and `Root` need no changes beyond the duration
constant. `CHANNEL_MARK_SOURCE_FRAMES` in `editTiming.ts` moves 195 -> 120, and
its test moves with it.

## Tests

The existing property in `madeByDecode.test.ts` is the one worth keeping: **the
tag must never render a handle that is not ours.** Scrambling was what made
that hard to guarantee; without it the property strengthens to an invariant
that every visible frame shows a contiguous prefix of `@ALCARAZATTACK`. The
test is retargeted rather than deleted.

New tests:

- Cursor is monotonic non-decreasing across type-out and monotonic
  non-increasing across sweep-back
- Cursor is within `[0, n]` at every frame of the timeline
- Every slot is `outline` for the whole hold phase — the sweep cannot leave a
  letter behind
- No slot returns to `solid` after the sweep has passed it
- The bar dips but never goes fully out while parked, since a cursor that
  blinks to nothing reads as a dropped frame at this size

## Verification

Assumed-correct is not good enough for the outline-over-bright-court case.

1. Render `AlcarazMadeBy-Preview` across the existing mixed light/dark gradient
2. Render the tag over a real sunlit-court still pulled from a cached source
3. Put both next to the `@example_creator_d` reference frames at matched scale
4. Confirm the name's cap height measures 24px in the rendered output, not in
   intent, and that only one line renders

If the outline fails over bright court, the fallback is the faint interior
tint discussed during design — outline plus a low-opacity white fill — which
preserves the read at a glance without letting a letter vanish into a court
line.

## Out of scope

`AlcarazAttackTextMark` and `AlcarazSubscribe` are untouched.

`AlcarazAttackCinematic` is touched in one narrow way: its five palette
constants are module-private today, so they move to a shared `brandPalette.ts`
that both it and the sign-off import. No behaviour changes there — it is an
extraction, and it exists so the sign-off and the intro title cannot drift to
different reds.
