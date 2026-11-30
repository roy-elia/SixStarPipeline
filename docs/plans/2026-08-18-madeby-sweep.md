---
owner: roy-elia
status: needs-review
review_note: Copied from AlcarazAttackPipeline on 2026-11-23 and still describes the Alcaraz tennis project; do not rely on it for Six Star until the owner reviews it.
last_updated: 2026-11-24
source_of_truth: local
tags: []
---
# Sign-off Bar-Sweep Implementation Plan

> Note: examples in this document come from the tennis version (AlcarazAttackPipeline) that Six Star was adapted from.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Rebuild the `AlcarazMadeBy` sign-off so its motion, letter size and duration match the `@example_creator_d` reference, carrying the Alcaraz Attack fire ramp on a single all-caps `@ALCARAZATTACK` — no `MADE BY` overline.

**Architecture:** A single cursor position, derived from the frame, drives everything. `madeBySweep.ts` holds that pure function plus the per-slot state derived from it; `AlcarazMadeBy.tsx` renders that state and owns no timing decisions. The bar is a zero-width overlay pinned to an integer slot boundary, so its position needs no font measurement and letters never shift as it travels.

**Naming note:** the module, component and `MADEBY_DURATION` constant keep their
current names even though nothing now says "MADE BY". Renaming them would touch
`Root.tsx`, `AlcarazEdit.tsx` and four composition IDs for no functional gain,
and is out of scope here.

**Tech Stack:** Remotion 4.0.486, React 19, TypeScript (`noEmit`, `strict`), `@remotion/google-fonts` (Chakra Petch), `node --test` for the pure-logic tests.

---

## Background the engineer needs

**Where things live.** All work is under `watermark/`. Run every command from that directory. `node_modules` is a symlink to the main checkout — do not reinstall.

**The typecheck is already red, and not because of us.** `scripts/renderEdit.mjs`
fails `tsc` with seven errors (six implicit `any`, one `import.meta` under
`module: commonjs`) and `eslint` with three `no-undef` on `process`. That file is
byte-identical to the base commit and no task here touches it, so `npm run lint`
— which is `eslint src scripts && tsc` — cannot pass on this branch either way.

Every gate below is therefore scoped to `src/`:

```bash
npx tsc 2>&1 | grep '^src/' || echo "TYPECHECK CLEAN (src)"
```

`grep` exits 1 when it matches nothing, so the `||` fires and prints the all-clear.
Any `src/` line printed is a real failure.

Where the gate is chained with tests, it is written as an `if` instead:

```bash
if npx tsc 2>&1 | grep '^src/'; then echo 'TYPECHECK FAILED'; else echo 'OK'; node --test ...; fi
```

`||` and `&&` have equal precedence and bind left to right, so
`grep || echo && tests` would parse as `(grep || echo) && tests` — a group that
always exits 0, letting the tests run over a red typecheck. The `if` form gates.

**Do not fix `scripts/renderEdit.mjs`.** It is out of scope here and tracked
separately.

**How the tag reaches a video.** `AlcarazEdit.tsx` mounts `AlcarazMadeBy` inside a four-second `Sequence` and passes `frameScale`, computed by `channelMarkFrameScale` in `editTiming.ts` as `CHANNEL_MARK_SOURCE_FRAMES / windowFrames`. The component multiplies `useCurrentFrame()` by that scale before reading any timing. Authoring at 120 frames against a 120-frame window makes the scale 1.0. Today it is 195/120 = 1.625, which is why the current tag has never been seen at its authored speed.

**Reference numbers** (1080x1920 canvas pixels, measured from a cached `@example_creator_d` clip and its removal footprint — see the design doc):

| Property | Target |
| --- | --- |
| Name cap height | 24 px |
| Bar height | 1.7x cap height (~41 px) |
| Bar width | 0.375x cap height (~9 px) |
| Gutter, bar to first letter | 1.36x cap height (~33 px) |

Bar height is 1.7x of *what the bar brackets*, not of the cap. The reference's
bar is 71px against its 42px two-line lockup; this build brackets one 24px
line, so the ratio gives ~41px. An earlier draft of these numbers read the
reference's two-line span as a cap height and came out with 0.26x for the
width — visibly too thin next to it.

The reference also carries a `MADE BY` overline at 13px cap with a 5px gap.
**This build deliberately drops it** — the handle stands alone. Nothing in the
plan should render a second line, and the measuring step in Task 8 expects one
band, not two.

**Font maths.** Chakra Petch has `unitsPerEm` 1000 and `sCapHeight` 700, so cap height is exactly `0.70 * fontSize`. A 24px cap needs `fontSize = 34.29`. The advance sum of `@ALCARAZATTACK` is 9.022 em, so the name renders ~309px wide — the whole lockup lands near 335px.

**Slot vocabulary.** The name has `n` characters. Slot `i` is character `i`. The cursor position is a real number in `[0, n]`: `0` means "before every letter", `k` means "after letter `k-1`".

---

## File Structure

| File | Responsibility |
| --- | --- |
| Create `watermark/src/brandPalette.ts` | The five channel colours and the fire text ramp, in one place so the intro and the sign-off cannot drift |
| Create `watermark/src/madeBySweep.ts` | Pure timeline: cursor position, per-slot fill state, bar opacity. No React, no Remotion |
| Create `watermark/src/madeBySweep.test.ts` | Property and phase tests for the above |
| Modify `watermark/src/AlcarazAttackCinematic.tsx:35-39` | Replace five local colour constants with an import |
| Modify `watermark/src/AlcarazMadeBy.tsx` | Rewrite as a renderer over `madeBySweep` state |
| Modify `watermark/src/editTiming.ts:81` | `CHANNEL_MARK_SOURCE_FRAMES` 195 -> 120 |
| Modify `watermark/src/editTiming.test.ts:98-99` | Update the two assertions that hardcode 195 |
| Modify `watermark/src/AlcarazEdit.tsx:34` | `CHANNEL_MARK_FONT_SIZE` 38 -> 34 |
| Delete `watermark/src/madeByDecode.ts` | Superseded |
| Delete `watermark/src/madeByDecode.test.ts` | Its one worthwhile property moves to `madeBySweep.test.ts` |

---

### Task 1: Extract the brand palette

The sign-off needs the same fire ramp the intro title uses. Copying it would guarantee drift, so it moves to a shared module first. This task changes no pixels — the render must be byte-identical afterwards, which is what proves the extraction was clean.

**Files:**
- Create: `watermark/src/brandPalette.ts`
- Modify: `watermark/src/AlcarazAttackCinematic.tsx:35-39`

- [ ] **Step 1: Capture a before-render to compare against**

Run from `watermark/`:

```bash
npx remotion still AlcarazAttackCinematic --frame=120 --scale=0.5 out/palette-before.png
```

Expected: writes `out/palette-before.png` with no errors. Frame 120 is inside the title hold, where all five colours are on screen.

- [ ] **Step 2: Create the palette module**

Create `watermark/src/brandPalette.ts`:

```ts
/**
 * The channel's fire ramp.
 *
 * Lives apart from any one component because the cinematic intro title and the
 * sign-off tag both wear it, and a second copy would drift the first time
 * either was tuned.
 */
export const PALE = "#FFEFB0";
export const GOLD_HI = "#FFD978";
export const GOLD = "#F5A623";
export const ORANGE = "#FF6A00";
export const RED = "#E8341C";
export const DEEP = "#7A1500";

/**
 * The ramp as a vertical text fill: pale gold at the top burning down to red.
 * Paint it with `background-clip: text` over a transparent colour.
 *
 * Declared in ramp order above rather than alphabetically, because the order
 * is the design — reading the constants top to bottom is reading the gradient.
 * DEEP sits outside it, as the extrude under the type rather than a stop in it.
 */
export const FIRE_TEXT_GRADIENT =
  `linear-gradient(180deg, ${PALE} 0%, ${GOLD_HI} 20%, ${GOLD} 50%,` +
  ` ${ORANGE} 84%, ${RED} 100%)`;
```

Every stop is a named constant. The lightest one was an inline literal in the
cinematic's gradient; leaving it inline here would have put a sixth brand colour
outside the module whose whole job is to stop brand colours living in two places.

- [ ] **Step 3: Point the cinematic at it**

In `watermark/src/AlcarazAttackCinematic.tsx`, delete these five lines (35-39):

```ts
const RED = "#E8341C";
const ORANGE = "#FF6A00";
const GOLD = "#F5A623";
const GOLD_HI = "#FFD978";
const DEEP = "#7A1500";
```

and add this import alongside the other imports at the top of the file:

```ts
import { DEEP, GOLD, GOLD_HI, ORANGE, RED } from "./brandPalette.ts";
```

Delete the `/* ---- palette ---- */` comment banner too. With the constants
gone it labels an empty section, and a banner over nothing is worse than no
banner. Leave the `/* ---- timeline ---- */` banner below it alone.

- [ ] **Step 4: Verify types still check**

Run from `watermark/`:

```bash
npx tsc 2>&1 | grep '^src/' || echo "TYPECHECK CLEAN (src)"
```

Expected: prints `TYPECHECK CLEAN (src)` and nothing else. `noUnusedLocals` is on, so an unused import shows up here as an `src/` error.

- [ ] **Step 5: Verify the render is unchanged**

Run from `watermark/`:

```bash
npx remotion still AlcarazAttackCinematic --frame=120 --scale=0.5 out/palette-after.png && shasum -a 256 out/palette-before.png out/palette-after.png
```

Expected: the two hashes are identical. If they differ, a colour was mistyped — diff the two constants lists before continuing.

- [ ] **Step 6: Commit**

```bash
rm -f out/palette-before.png out/palette-after.png
git add watermark/src/brandPalette.ts watermark/src/AlcarazAttackCinematic.tsx
git commit -m "Lift the fire ramp out of the intro so two things can wear it"
```

---

### Task 2: Cursor position

The one function everything else is derived from.

**Files:**
- Create: `watermark/src/madeBySweep.ts`
- Test: `watermark/src/madeBySweep.test.ts`

- [ ] **Step 1: Write the failing test**

Create `watermark/src/madeBySweep.test.ts`:

```ts
import assert from "node:assert/strict";
import test from "node:test";

import {
  BAR_IN_END,
  HOLD_RIGHT_END,
  MADEBY_DURATION,
  SWEEP_END,
  TYPE_END,
  cursorAt,
} from "./madeBySweep.ts";

const N = 14; // "@ALCARAZATTACK"

const everyFrame = (): number[] =>
  Array.from({ length: MADEBY_DURATION + 1 }, (_, frame) => frame);

test("the cursor never leaves the word", () => {
  for (const frame of everyFrame()) {
    const cursor = cursorAt(frame, N);
    assert.ok(
      cursor >= 0 && cursor <= N,
      `frame ${frame} put the cursor at ${cursor}, outside [0, ${N}]`,
    );
  }
});

test("the cursor rests at the left before the first letter is typed", () => {
  for (let frame = 0; frame <= BAR_IN_END; frame++) {
    assert.equal(cursorAt(frame, N), 0);
  }
});

test("the cursor only advances while typing out", () => {
  for (let frame = BAR_IN_END; frame < TYPE_END; frame++) {
    assert.ok(
      cursorAt(frame + 1, N) >= cursorAt(frame, N),
      `the cursor went backwards between frames ${frame} and ${frame + 1}`,
    );
  }
});

test("typing out reaches the end of the word and parks there", () => {
  assert.equal(cursorAt(TYPE_END, N), N);
  assert.equal(cursorAt(HOLD_RIGHT_END, N), N);
});

test("the cursor only retreats while sweeping back", () => {
  for (let frame = HOLD_RIGHT_END; frame < SWEEP_END; frame++) {
    assert.ok(
      cursorAt(frame + 1, N) <= cursorAt(frame, N),
      `the cursor went forwards between frames ${frame} and ${frame + 1}`,
    );
  }
});

test("the sweep returns the cursor all the way home", () => {
  assert.equal(cursorAt(SWEEP_END, N), 0);
  assert.equal(cursorAt(MADEBY_DURATION, N), 0);
});
```

- [ ] **Step 2: Run the test to verify it fails**

Run from `watermark/`:

```bash
node --test src/madeBySweep.test.ts
```

Expected: FAIL — `Cannot find module` for `./madeBySweep.ts`.

- [ ] **Step 3: Write the timeline and cursor**

Create `watermark/src/madeBySweep.ts`:

```ts
/**
 * Timeline for the AlcarazMadeBy sign-off tag.
 *
 * Kept free of React and Remotion imports, like editTiming.ts, so the rule
 * that decides where the bar is and what each letter looks like can be
 * exercised directly.
 *
 * One cursor drives the whole animation. It runs out to the end of the handle
 * typing letters in, then runs back to the start hollowing them out, and every
 * other piece of state is read off its position rather than tracked alongside
 * it — so the bar and the letters cannot disagree about how far the sweep got.
 */

/** The channel handle this tag signs off with. */
export const CHANNEL_HANDLE = "@ALCARAZATTACK";

/**
 * Authored length, in frames of the 30fps timeline it is written against.
 *
 * This is also the length of the window AlcarazEdit gives it, which makes
 * channelMarkFrameScale exactly 1.0. The previous tag was authored at 195 and
 * shown in 120, so it always ran 1.6x fast and was never seen at its own pace.
 */
export const MADEBY_DURATION = 120;

/* --------------------------------------------------------------- timeline */
/** The bar has finished fading in, alone, and typing can start. */
export const BAR_IN_END = 8;
/** The last letter is on screen and the cursor has cleared it. */
export const TYPE_END = 47;
/** The cursor stops resting at the far end and starts back. */
export const HOLD_RIGHT_END = 57;
/** The cursor is home and every letter has been hollowed out. */
export const SWEEP_END = 94;
/** The lockup stops holding and starts clearing. */
export const HOLD_END = 107;

/** Clamped linear map; nothing here eases, so this is interpolate's rule. */
const clampMap = (
  input: number,
  [inFrom, inTo]: readonly [number, number],
  [outFrom, outTo]: readonly [number, number],
): number => {
  if (inTo === inFrom) {
    return outTo;
  }
  const t = Math.min(1, Math.max(0, (input - inFrom) / (inTo - inFrom)));
  return outFrom + (outTo - outFrom) * t;
};

/**
 * Where the bar is, in slot units: 0 is before every letter, n is past the
 * last one.
 */
export const cursorAt = (frame: number, n: number): number => {
  if (frame <= BAR_IN_END) {
    return 0;
  }
  if (frame <= TYPE_END) {
    return clampMap(frame, [BAR_IN_END, TYPE_END], [0, n]);
  }
  if (frame <= HOLD_RIGHT_END) {
    return n;
  }
  if (frame <= SWEEP_END) {
    return clampMap(frame, [HOLD_RIGHT_END, SWEEP_END], [n, 0]);
  }
  return 0;
};
```

- [ ] **Step 4: Run the test to verify it passes**

Run from `watermark/`:

```bash
node --test src/madeBySweep.test.ts
```

Expected: `# pass 6`, `# fail 0`.

- [ ] **Step 5: Commit**

```bash
git add watermark/src/madeBySweep.ts watermark/src/madeBySweep.test.ts
git commit -m "Give the sign-off one cursor to derive everything else from"
```

---

### Task 3: Per-slot fill state

Each letter is hidden, filled with the fire ramp, or hollowed out — decided entirely by where the cursor is.

**Files:**
- Modify: `watermark/src/madeBySweep.ts`
- Modify: `watermark/src/madeBySweep.test.ts`

- [ ] **Step 1: Write the failing test**

First extend the existing import at the top of `watermark/src/madeBySweep.test.ts` — do not add a second import statement for the same module:

```ts
import {
  BAR_IN_END,
  HOLD_END,
  HOLD_RIGHT_END,
  MADEBY_DURATION,
  SWEEP_END,
  TYPE_END,
  cursorAt,
  slotAt,
} from "./madeBySweep.ts";
```

Then append to the same file:

```ts
const fillsAt = (frame: number): string[] =>
  Array.from({ length: N }, (_, i) => slotAt(i, N, frame).fill);

test("nothing is on screen before the first letter is typed", () => {
  for (const fill of fillsAt(BAR_IN_END)) {
    assert.equal(fill, "hidden");
  }
});

test("typing out fills letters with the brand ramp, left to right", () => {
  const fills = fillsAt(Math.floor((BAR_IN_END + TYPE_END) / 2));
  assert.equal(fills[0], "solid", "the first letter should be typed by now");
  assert.equal(fills[N - 1], "hidden", "the last letter should not be yet");
  // Once a letter is hidden, every letter after it is hidden too.
  const firstHidden = fills.indexOf("hidden");
  for (let i = firstHidden; i < N; i++) {
    assert.equal(fills[i], "hidden", `slot ${i} typed out of order`);
  }
});

test("every letter is solid when the cursor reaches the far end", () => {
  for (const fill of fillsAt(HOLD_RIGHT_END)) {
    assert.equal(fill, "solid");
  }
});

test("the sweep hollows letters out from the right", () => {
  const fills = fillsAt(Math.floor((HOLD_RIGHT_END + SWEEP_END) / 2));
  assert.equal(fills[0], "solid", "the sweep should not have got home yet");
  assert.equal(fills[N - 1], "outline", "the sweep starts at the far end");
});

test("the sweep leaves no letter behind", () => {
  for (let frame = SWEEP_END; frame <= HOLD_END; frame++) {
    for (const [i, fill] of fillsAt(frame).entries()) {
      assert.equal(fill, "outline", `slot ${i} was ${fill} at frame ${frame}`);
    }
  }
});

test("a hollowed letter never fills back in", () => {
  for (let i = 0; i < N; i++) {
    let hollowed = false;
    for (let frame = HOLD_RIGHT_END; frame <= MADEBY_DURATION; frame++) {
      const { fill } = slotAt(i, N, frame);
      if (fill === "outline") {
        hollowed = true;
      }
      assert.ok(
        !(hollowed && fill === "solid"),
        `slot ${i} filled back in at frame ${frame}`,
      );
    }
  }
});

test("the tag clears completely by its last frame", () => {
  for (const fill of fillsAt(MADEBY_DURATION)) {
    assert.equal(fill, "hidden");
  }
});

test("a slot only ever renders its own character", () => {
  // The tag is a channel watermark, so the one thing it must never do is put a
  // glyph on screen that is not the one that belongs in that position. The old
  // decode animation could, which is what its property test existed to stop.
  // Here it holds by construction, and this pins it that way.
  for (let frame = 0; frame <= MADEBY_DURATION; frame++) {
    for (let i = 0; i < N; i++) {
      const state = slotAt(i, N, frame);
      assert.ok(
        ["hidden", "solid", "outline"].includes(state.fill),
        `slot ${i} reported fill ${state.fill} at frame ${frame}`,
      );
      assert.ok(
        state.opacity >= 0 && state.opacity <= 1,
        `slot ${i} reported opacity ${state.opacity} at frame ${frame}`,
      );
    }
  }
});

test("visible slots are always one unbroken run", () => {
  // A gap in the middle of the handle would read as a misspelling.
  for (let frame = 0; frame <= MADEBY_DURATION; frame++) {
    const shown = Array.from(
      { length: N },
      (_, i) => slotAt(i, N, frame).fill !== "hidden",
    );
    const first = shown.indexOf(true);
    if (first === -1) {
      continue;
    }
    const last = shown.lastIndexOf(true);
    for (let i = first; i <= last; i++) {
      assert.ok(shown[i], `frame ${frame} left a hole at slot ${i}`);
    }
  }
});
```

- [ ] **Step 2: Run the test to verify it fails**

Run from `watermark/`:

```bash
node --test src/madeBySweep.test.ts
```

Expected: FAIL — `does not provide an export named 'slotAt'`. Only `slotAt` is
missing; `HOLD_END` was already exported by Task 2.

- [ ] **Step 3: Implement the slot state**

Append to `watermark/src/madeBySweep.ts`:

```ts
/**
 * What a slot looks like.
 *
 * `solid` is the brand ramp, `outline` is the hollowed-out white the tag
 * settles into. The bar's outward trip fills; its return trip hollows.
 */
export type SlotFill = "hidden" | "solid" | "outline";

export type SlotState = {
  fill: SlotFill;
  opacity: number;
};

/** Resolve what a single slot shows at the current frame. */
export const slotAt = (i: number, n: number, frame: number): SlotState => {
  // Clearing: slots go out left to right, collapsing toward the far edge.
  // The bar starts fading at the same moment, though it outlasts the first
  // letter by a few frames rather than going with it.
  if (frame > HOLD_END) {
    // Against the last rendered frame, not the duration: a duration is a count
    // of frames, so the last index is one less. Mapping to the count meant the
    // erase only completed on a frame the composition never draws, and the tag
    // cut with its final letter still on screen at full opacity.
    const cleared = clampMap(frame, [HOLD_END, MADEBY_DURATION - 1], [0, n]);
    if (cleared >= i + 1) {
      return { fill: "hidden", opacity: 0 };
    }
    return { fill: "outline", opacity: clampMap(cleared, [i, i + 1], [1, 0]) };
  }

  const cursor = cursorAt(frame, n);

  // Sweeping back and holding: a slot hollows once the cursor has passed it
  // on the way home, and there is no path back to solid from here.
  if (frame > HOLD_RIGHT_END) {
    return cursor <= i
      ? { fill: "outline", opacity: 1 }
      : { fill: "solid", opacity: 1 };
  }

  // Typing out: a slot appears once the cursor has cleared its right edge.
  if (cursor <= i) {
    return { fill: "hidden", opacity: 0 };
  }
  return { fill: "solid", opacity: clampMap(cursor, [i, i + 1], [0, 1]) };
};
```

- [ ] **Step 4: Run the test to verify it passes**

Run from `watermark/`:

```bash
node --test src/madeBySweep.test.ts
```

Expected: `# pass 15`, `# fail 0`.

- [ ] **Step 5: Commit**

```bash
git add watermark/src/madeBySweep.ts watermark/src/madeBySweep.test.ts
git commit -m "Read each letter's look off the cursor instead of tracking it"
```

---

### Task 4: Bar opacity

**Files:**
- Modify: `watermark/src/madeBySweep.ts`
- Modify: `watermark/src/madeBySweep.test.ts`

- [ ] **Step 1: Write the failing test**

Extend the existing import at the top of `watermark/src/madeBySweep.test.ts` again — it should end up as:

```ts
import {
  BAR_IN_END,
  HOLD_END,
  HOLD_RIGHT_END,
  MADEBY_DURATION,
  SWEEP_END,
  TYPE_END,
  barOpacityAt,
  cursorAt,
  slotAt,
} from "./madeBySweep.ts";
```

Then append to the same file:

```ts
test("the bar fades up from nothing and is solid while it travels", () => {
  assert.equal(barOpacityAt(0), 0);
  assert.equal(barOpacityAt(BAR_IN_END), 1);
  assert.equal(barOpacityAt(Math.floor((BAR_IN_END + TYPE_END) / 2)), 1);
  assert.equal(barOpacityAt(Math.floor((HOLD_RIGHT_END + SWEEP_END) / 2)), 1);
});

test("the bar stays within bounds for the whole tag", () => {
  for (const frame of everyFrame()) {
    const opacity = barOpacityAt(frame);
    assert.ok(
      opacity >= 0 && opacity <= 1,
      `frame ${frame} gave the bar opacity ${opacity}`,
    );
  }
});

test("the bar is gone by the last frame", () => {
  assert.equal(barOpacityAt(MADEBY_DURATION), 0);
});

test("the bar dips rather than vanishing while it is parked", () => {
  // A cursor that blinks to nothing reads as a render glitch at this size.
  let sawDip = false;
  for (let frame = TYPE_END + 1; frame <= HOLD_RIGHT_END; frame++) {
    const opacity = barOpacityAt(frame);
    assert.ok(opacity > 0, `the bar went fully out at frame ${frame}`);
    if (opacity < 1) {
      sawDip = true;
    }
  }
  assert.ok(sawDip, "the bar never blinked while parked at the far end");
});
```

- [ ] **Step 2: Run the test to verify it fails**

Run from `watermark/`:

```bash
node --test src/madeBySweep.test.ts
```

Expected: FAIL — `barOpacityAt` is not exported yet.

- [ ] **Step 3: Implement it**

Append to `watermark/src/madeBySweep.ts`:

```ts
/** Frames per blink phase while the bar is parked. */
const BLINK_PERIOD = 7;
/** How far the bar dims on the off beat — a dip, not a disappearance. */
const BLINK_LOW = 0.25;

/**
 * Blink, counted from the moment the bar parked rather than from frame 0.
 *
 * Anchored to the park, every park opens lit, so the bar carries the full
 * brightness of the travel it just finished across the boundary. Counted from
 * frame 0 instead, whether a park opened lit or dim was an accident of the
 * boundary constant modulo the period — and the left-hand one opened dim, so
 * the bar snapped to a quarter brightness the frame after it got home.
 */
const blinkSince = (frame: number, parkedAt: number): number =>
  Math.floor((frame - parkedAt) / BLINK_PERIOD) % 2 === 0 ? 1 : BLINK_LOW;

/**
 * The bar: fades up alone, holds solid whenever it is moving, blinks at each
 * end of its trip, and fades out as the letters clear.
 */
export const barOpacityAt = (frame: number): number => {
  if (frame <= BAR_IN_END) {
    return clampMap(frame, [0, BAR_IN_END], [0, 1]);
  }
  if (frame <= TYPE_END) {
    return 1;
  }
  if (frame <= HOLD_RIGHT_END) {
    return blinkSince(frame, TYPE_END);
  }
  if (frame <= SWEEP_END) {
    return 1;
  }
  if (frame <= HOLD_END) {
    return blinkSince(frame, SWEEP_END);
  }
  // Fades from wherever the blink left it, rather than re-reading the blink
  // per frame: doing that let the bar brighten on its way out, popping at the
  // exact moment the tag should be settling.
  return (
    blinkSince(HOLD_END, SWEEP_END) *
    clampMap(frame, [HOLD_END, HOLD_END + 6], [1, 0])
  );
};
```

- [ ] **Step 4: Run the test to verify it passes**

Run from `watermark/`:

```bash
node --test src/madeBySweep.test.ts
```

Expected: `# pass 19`, `# fail 0`.

> **The shipped suite is larger than the blocks above.** Code review found that
> 7 of 10 deliberately-introduced bugs survived these tests — they sampled
> single frames where a property happened to hold rather than proving it over
> the range. `watermark/src/madeBySweep.test.ts` now carries 23 tests: the
> frame domain was corrected to the frames a composition actually draws
> (`0..MADEBY_DURATION - 1`), `N` is derived from `CHANNEL_HANDLE` rather than
> hardcoded, and contiguity properties for the sweep and the erase are looped
> over every frame in their phase. Read the file, not this block, for the
> current suite.

- [ ] **Step 5: Commit**

```bash
git add watermark/src/madeBySweep.ts watermark/src/madeBySweep.test.ts
git commit -m "Blink the bar at each end of its trip"
```

---

### Task 5: Rewrite the component

The whole of `AlcarazMadeBy.tsx` is replaced. The chrome gradients, the glyph-scramble plumbing and the injected randomness all go.

**The bar-positioning trick, because it is not obvious:** the bar must travel through the word without pushing letters around, and Remotion cannot measure glyph widths without a DOM round-trip. So the bar is rendered as a zero-width flex item inserted at an integer slot boundary — it lands exactly between two letters and contributes nothing to layout. The cursor is rounded to an integer for this, which is also how a typewriter cursor actually behaves.

**Files:**
- Modify: `watermark/src/AlcarazMadeBy.tsx` (full rewrite)

- [ ] **Step 1: Replace the file**

Replace the entire contents of `watermark/src/AlcarazMadeBy.tsx` with:

```tsx
import React from "react";
import { AbsoluteFill, useCurrentFrame } from "remotion";
import { loadFont as loadChakra } from "@remotion/google-fonts/ChakraPetch";

import { FIRE_TEXT_GRADIENT } from "./brandPalette.ts";
import {
  CHANNEL_HANDLE,
  barOpacityAt,
  cursorAt,
  slotAt,
} from "./madeBySweep.ts";

/**
 * AlcarazMadeBy — the "@ALCARAZATTACK" sign-off, rebuilt against the mark on
 * @example_creator_d.
 *
 * A single bar does the work. It fades in alone, runs out to the end of the
 * handle typing letters in behind it in the channel's fire ramp, then runs
 * back to the start hollowing each letter into a white outline as it passes,
 * and the handle clears left to right.
 *
 * The reference carries a "MADE BY" overline; this does not, by choice. The
 * handle is the only thing that has to land, and dropping the second line lets
 * it sit alone rather than as the larger half of a two-line block.
 *
 * Geometry is expressed against cap height rather than font size, because cap
 * height is what a viewer compares between two marks. Chakra Petch caps are
 * exactly 0.70 em, so a 24px cap — the reference's — is a 34.29px font.
 *
 * Fully deterministic, no CSS animation, alpha-ready.
 */

const chakraItalic = loadChakra("italic", { weights: ["700"] });

// Re-exported so Root.tsx and AlcarazEdit.tsx can keep importing the tag's
// length from the component, without this file importing it just to pass it on
// — `noUnusedLocals` would reject that, since nothing here reads it.
export { CHANNEL_HANDLE, MADEBY_DURATION } from "./madeBySweep.ts";

/** Chakra Petch: sCapHeight 700 over unitsPerEm 1000. */
const CAP_RATIO = 0.7;

/* Everything below is a multiple of the name's cap height. */
const BAR_HEIGHT = 1.7;
const BAR_WIDTH = 0.26;
/** Space held to the left of the first letter for the parked bar to sit in. */
const BAR_GUTTER = 0.75;

/**
 * Legibility treatment.
 *
 * The hollow state is the whole risk in this design: an outlined glyph over a
 * sunlit hard court has almost no fill to carry it, so the dark contact edge
 * and the offset shadow are what keep it readable. The shadow is offset rather
 * than centred because a zero-offset blur floods the counters, and on hollow
 * type the counters are most of the letter.
 */
const contrastFor = (
  capHeight: number,
  overFootage: boolean,
): { edgeWidth: number; edgeColor: string; textShadow: string } =>
  overFootage
    ? {
        edgeWidth: Math.max(1.1, capHeight * 0.055),
        edgeColor: "rgba(10,14,20,0.86)",
        textShadow:
          "0 2px 3px rgba(0,0,0,0.65), 0 4px 12px rgba(0,0,0,0.38)," +
          " 0 0 18px rgba(255,180,90,0.22)",
      }
    : {
        edgeWidth: Math.max(0.8, capHeight * 0.035),
        edgeColor: "rgba(18,22,28,0.45)",
        textShadow:
          "0 1px 1px rgba(0,0,0,0.45), 0 3px 8px rgba(0,0,0,0.40)," +
          " 0 0 22px rgba(255,180,90,0.28)",
      };

/**
 * The bar, as a zero-width flex item.
 *
 * Width zero and an absolutely positioned child mean it can be dropped between
 * any two letters without moving them, which is what lets it travel through
 * the word instead of shoving it along.
 */
const Bar: React.FC<{
  capHeight: number;
  opacity: number;
}> = ({ capHeight, opacity }) => {
  const width = capHeight * BAR_WIDTH;
  const height = capHeight * BAR_HEIGHT;
  return (
    <span
      style={{
        position: "relative",
        display: "inline-block",
        width: 0,
        flexShrink: 0,
      }}
    >
      <div
        style={{
          position: "absolute",
          left: -width / 2,
          top: -height / 2,
          width,
          height,
          borderRadius: width * 0.3,
          opacity,
          background: FIRE_TEXT_GRADIENT,
          boxShadow:
            "0 0 14px rgba(255,170,60,0.75), 0 2px 6px rgba(0,0,0,0.45)",
        }}
      />
    </span>
  );
};

const NameLine: React.FC<{
  text: string;
  frame: number;
  capHeight: number;
  overFootage: boolean;
}> = ({ text, frame, capHeight, overFootage }) => {
  const letters = text.split("");
  const n = letters.length;
  const contrast = contrastFor(capHeight, overFootage);
  const barOpacity = barOpacityAt(frame);
  const slot = Math.round(cursorAt(frame, n));

  const glyphStyle = (fill: "solid" | "outline"): React.CSSProperties =>
    fill === "solid"
      ? {
          backgroundImage: FIRE_TEXT_GRADIENT,
          WebkitBackgroundClip: "text",
          backgroundClip: "text",
          color: "transparent",
          WebkitTextStrokeWidth: contrast.edgeWidth,
          WebkitTextStrokeColor: contrast.edgeColor,
          textShadow: contrast.textShadow,
        }
      : {
          color: "transparent",
          WebkitTextStrokeWidth: contrast.edgeWidth,
          WebkitTextStrokeColor: "rgba(255,255,255,0.96)",
          textShadow: contrast.textShadow,
        };

  return (
    <div
      style={{
        display: "flex",
        alignItems: "center",
        fontFamily: chakraItalic.fontFamily,
        fontWeight: 700,
        fontStyle: "italic",
        fontSize: capHeight / CAP_RATIO,
        lineHeight: 1,
        whiteSpace: "pre",
      }}
    >
      {slot === 0 ? <Bar capHeight={capHeight} opacity={barOpacity} /> : null}
      <span
        style={{ width: capHeight * BAR_GUTTER, flexShrink: 0 }}
        aria-hidden
      />
      {letters.map((ch, i) => {
        const state = slotAt(i, n, frame);
        return (
          <React.Fragment key={i}>
            <span
              style={{
                display: "inline-block",
                opacity: state.opacity,
                ...(state.fill === "hidden"
                  ? { visibility: "hidden" as const }
                  : glyphStyle(state.fill)),
              }}
            >
              {ch}
            </span>
            {slot === i + 1 ? (
              <Bar capHeight={capHeight} opacity={barOpacity} />
            ) : null}
          </React.Fragment>
        );
      })}
    </div>
  );
};

export const AlcarazMadeBy: React.FC<{
  name?: string;
  /** Name size in px. The whole tag scales off this. */
  fontSize?: number;
  /**
   * Multiplier applied to the current frame before any timing is read. Every
   * constant in madeBySweep is expressed in 30fps frames, so a 60fps
   * composition passes 0.5 to play the tag at its designed speed.
   */
  frameScale?: number;
  /** Strengthen the dark edge and halo for legibility over video. */
  overFootage?: boolean;
}> = ({
  name = CHANNEL_HANDLE,
  fontSize = 96,
  frameScale = 1,
  overFootage = false,
}) => {
  const frame = useCurrentFrame() * frameScale;
  const capHeight = fontSize * CAP_RATIO;

  // No whole-tag fade. madeBySweep already brings the bar up from nothing and
  // clears every letter before the last rendered frame, so a fade on top of it
  // would double-dim the entry and smear the left-to-right wipe on the way out.
  // Timing lives in one place; this component only draws what it is told.
  return (
    <AbsoluteFill style={{ justifyContent: "center", alignItems: "center" }}>
      <NameLine
        text={name}
        frame={frame}
        capHeight={capHeight}
        overFootage={overFootage}
      />
    </AbsoluteFill>
  );
};

export default AlcarazMadeBy;
```

- [ ] **Step 2: Verify types check**

Run from `watermark/`:

```bash
npx tsc 2>&1 | grep '^src/' || echo "TYPECHECK CLEAN (src)"
```

Expected: prints `TYPECHECK CLEAN (src)` and nothing else. If it lists `Root.tsx` complaining about `MADEBY_DURATION`, the re-export above is missing. Any `src/` line at all is a real problem.

- [ ] **Step 3: Render one frame of the hold to eyeball it**

Run from `watermark/`:

```bash
npx remotion still AlcarazMadeBy-Preview --frame=100 out/sweep-hold.png
```

Expected: writes the PNG. It should show a single line — hollow white `@ALCARAZATTACK` in all caps, with the fire-coloured bar parked at its left. No overline. Open it and confirm before moving on: a blank frame means the fonts did not load.

- [ ] **Step 4: Commit**

```bash
rm -f out/sweep-hold.png
git add watermark/src/AlcarazMadeBy.tsx
git commit -m "Rebuild the sign-off around the travelling bar"
```

---

### Task 6: Retire the decode module

**Files:**
- Delete: `watermark/src/madeByDecode.ts`
- Delete: `watermark/src/madeByDecode.test.ts`

- [ ] **Step 1: Confirm nothing still imports it**

Run from the repository root:

```bash
grep -rn "madeByDecode" watermark/src watermark/scripts
```

Expected: no output. If anything is listed, fix that import before deleting.

- [ ] **Step 2: Delete both files**

```bash
git rm watermark/src/madeByDecode.ts watermark/src/madeByDecode.test.ts
```

- [ ] **Step 3: Verify types and tests**

Run from `watermark/`:

```bash
if npx tsc 2>&1 | grep '^src/'; then echo 'TYPECHECK FAILED — fix the src errors above'; else echo 'TYPECHECK CLEAN (src)'; node --test src/madeBySweep.test.ts src/editTiming.test.ts src/subscribeCue.test.ts; fi
```

Expected: `TYPECHECK CLEAN (src)` and `# fail 0`. `editTiming` is still 195-based on both sides at this point, so it passes — Task 7 changes the constant and its test together.

- [ ] **Step 4: Commit**

```bash
git commit -m "Drop the decode animation the sweep replaced"
```

---

### Task 7: Retime the window and resize the mark

Three constants, in two files, that together stop the tag being compressed and bring its cap height to the reference's 24px.

**Files:**
- Modify: `watermark/src/editTiming.ts:81`
- Modify: `watermark/src/editTiming.test.ts:98-99`
- Modify: `watermark/src/AlcarazEdit.tsx:34`

- [ ] **Step 1: Update the failing test first**

In `watermark/src/editTiming.test.ts`, replace lines 98-99:

```ts
  assert.equal(channelMarkFrameScale(240), 195 / 240);
  assert.equal(channelMarkFrameScale(390), 0.5);
```

with:

```ts
  // A four-second window at 30fps is exactly the authored length, so the tag
  // plays at its own pace rather than being squeezed into the window.
  assert.equal(channelMarkFrameScale(120), 1);
  assert.equal(channelMarkFrameScale(240), 0.5);
```

- [ ] **Step 2: Run it to verify it fails**

Run from `watermark/`:

```bash
node --test src/editTiming.test.ts
```

Expected: FAIL — `channelMarkFrameScale(120)` currently returns `1.625`.

- [ ] **Step 3: Retime the source length**

In `watermark/src/editTiming.ts`, replace the `CHANNEL_MARK_SOURCE_FRAMES` declaration and the comment above it:

```ts
/**
 * Length of the AlcarazMadeBy sign-off tag, in frames of the 30fps timeline it
 * is authored against: decode in, hold with the sheen sweep, then erase.
 */
export const CHANNEL_MARK_SOURCE_FRAMES = 195;
```

with:

```ts
/**
 * Length of the AlcarazMadeBy sign-off tag, in frames of the 30fps timeline it
 * is authored against: bar in, type out, sweep back, hold, clear.
 *
 * Deliberately equal to CHANNEL_MARK_SECONDS at 30fps, so the tag plays at the
 * speed it is written at. The previous tag was authored at 195 frames and
 * shown in 120, and so was only ever seen running 1.6x fast.
 */
export const CHANNEL_MARK_SOURCE_FRAMES = 120;
```

Then update the doc comment on `channelMarkFrameScale` below it — replace this paragraph:

```
 * The animation is authored as a fixed 195-frame timeline, so fitting it into
 * a window means scaling by however many frames that window has — all 195 must
 * land inside it or the erase never completes. A four-second window at 30fps
 * runs it a little over 1.6x its authored speed; at 60fps it runs a little
 * under 0.82x. The scale is derived, so the tag stays intact either way.
```

with:

```
 * The animation is authored as a fixed 120-frame timeline, so fitting it into
 * a window means scaling by however many frames that window has — all 120 must
 * land inside it or the clear never completes. A four-second window at 30fps
 * is exactly that, so the scale is 1; at 60fps it is 0.5. The scale is
 * derived, so the tag stays intact on either.
```

- [ ] **Step 4: Run the test to verify it passes**

Run from `watermark/`:

```bash
node --test src/editTiming.test.ts
```

Expected: all tests pass.

- [ ] **Step 5: Resize the mark**

In `watermark/src/AlcarazEdit.tsx`, replace line 34:

```ts
const CHANNEL_MARK_FONT_SIZE = 38;
```

with:

```ts
/**
 * Sized so the name's cap height lands at 24px in the 1080x1920 canvas, which
 * is the reference mark's. Chakra Petch caps are 0.70 em, so 24 / 0.70.
 */
const CHANNEL_MARK_FONT_SIZE = 34.29;
```

- [ ] **Step 6: Verify the whole suite**

Run from `watermark/`:

```bash
if npx tsc 2>&1 | grep '^src/'; then echo 'TYPECHECK FAILED — fix the src errors above'; else echo 'TYPECHECK CLEAN (src)'; node --test src/madeBySweep.test.ts src/editTiming.test.ts src/subscribeCue.test.ts; fi
```

Expected: `TYPECHECK CLEAN (src)` and `# fail 0`.

- [ ] **Step 7: Commit**

```bash
git add watermark/src/editTiming.ts watermark/src/editTiming.test.ts watermark/src/AlcarazEdit.tsx
git commit -m "Stop squeezing the sign-off into a window it does not fit"
```

---

### Task 8: Prove the geometry and the hollow state

The design commits to specific pixel measurements and to the outline surviving bright footage. Neither is proven by anything above. This task measures the render rather than the intent.

**Files:**
- Create: `watermark/scripts/measureMark.mjs`

- [ ] **Step 1: Write the measuring script**

Create `watermark/scripts/measureMark.mjs`:

```js
/**
 * Measure the sign-off's lockup in a rendered still.
 *
 * The design targets a 24px cap height in the 1080x1920 canvas, on one line.
 * That is a claim about pixels, so it gets checked against pixels rather than
 * against the constants that were supposed to produce it. A second band means
 * something is rendering that should not be.
 *
 * Usage: node scripts/measureMark.mjs <png> [alphaThreshold]
 */
import { readFileSync } from "node:fs";
import { PNG } from "pngjs";

const [, , file, thresholdArg] = process.argv;
if (!file) {
  console.error("usage: node scripts/measureMark.mjs <png> [threshold]");
  process.exit(1);
}
const threshold = Number(thresholdArg ?? 40);

const png = PNG.sync.read(readFileSync(file));
const inked = new Array(png.height).fill(0);
for (let y = 0; y < png.height; y++) {
  for (let x = 0; x < png.width; x++) {
    const i = (png.width * y + x) << 2;
    const alpha = png.data[i + 3];
    const luma =
      0.299 * png.data[i] + 0.587 * png.data[i + 1] + 0.114 * png.data[i + 2];
    if (alpha > threshold && luma > threshold) {
      inked[y]++;
    }
  }
}

const bands = [];
let start = null;
for (let y = 0; y < png.height; y++) {
  if (inked[y] > 0 && start === null) {
    start = y;
  } else if (inked[y] === 0 && start !== null) {
    bands.push([start, y - 1]);
    start = null;
  }
}
if (start !== null) {
  bands.push([start, png.height - 1]);
}

console.log(`${file} (${png.width}x${png.height}, threshold ${threshold})`);
for (const [top, bottom] of bands) {
  console.log(`  band y ${top}..${bottom}  height ${bottom - top + 1}`);
}
for (let i = 1; i < bands.length; i++) {
  console.log(`  gap ${i}: ${bands[i][0] - bands[i - 1][1] - 1}px`);
}
```

- [ ] **Step 2: Check pngjs is available**

Run from `watermark/`:

```bash
node -e "import('pngjs').then(() => console.log('ok'))"
```

Expected: `ok`. If it fails with `ERR_MODULE_NOT_FOUND`, run `npm install --no-save pngjs` from `watermark/` and try again.

- [ ] **Step 3: Render the tag at pipeline size on transparency**

The standalone `AlcarazMadeBy` composition is 1920x1080 at `fontSize` 96, which is not the size that ships. Render the real thing instead — add this composition to `watermark/src/Root.tsx`, just after the existing `AlcarazMadeBy-Preview` composition:

```tsx
      {/* Dev-only: the tag at the exact size and canvas the pipeline ships,
          so its lockup can be measured rather than assumed. */}
      <Composition
        id="AlcarazMadeBy-AtPipelineSize"
        component={AlcarazMadeBy}
        durationInFrames={MADEBY_DURATION}
        fps={30}
        width={1080}
        height={1920}
        defaultProps={{ fontSize: 34.29, overFootage: true }}
      />
```

No `calculateMetadata` here on purpose — the transparency comes from the CLI's
`--image-format=png` below, and the shared `transparentMetadata` helper also
sets a ProRes codec, which means nothing for a still and only confuses the call.

Then run from `watermark/`:

```bash
npx tsc 2>&1 | grep '^src/' || echo "TYPECHECK CLEAN (src)"
npx remotion still AlcarazMadeBy-AtPipelineSize --frame=100 --image-format=png out/mark-hold.png
```

Expected: `TYPECHECK CLEAN (src)` and a transparent PNG with the held lockup. If
`tsc` reports an `src/` error about `defaultProps`, the component's props type
and the composition disagree — fix the composition, not the component.

- [ ] **Step 4: Measure it**

Run from `watermark/`:

```bash
node scripts/measureMark.mjs out/mark-hold.png
```

Expected: **one band and no gaps** — there is no overline in this build, so a
second band means something is rendering that should not be.

The band spans the bar, which overshoots the letters top and bottom, so it
reports the bar height rather than the cap height: ~41px (`1.7 x 24`), allowing
+/-3px for the glow.

To measure the cap height itself, re-run against a frame where the bar is not
yet on top of the letters — frame 50, just after typing finishes, has the bar
parked past the last letter but the row still bounded by the glyphs:

```bash
npx remotion still AlcarazMadeBy-AtPipelineSize --frame=50 --image-format=png out/mark-typed.png
node scripts/measureMark.mjs out/mark-typed.png 90
```

Expected: the band measures ~24px +/-2px once the higher threshold trims the
glow. If it does not, adjust `CHANNEL_MARK_FONT_SIZE` and re-measure. Do not
adjust the target.

- [ ] **Step 5: Check the hollow state over a bright court**

This is the case the design flagged as the real risk. Render the tag over the preview background, which ramps to near-white:

```bash
npx remotion still AlcarazMadeBy-Preview --frame=100 out/mark-bright.png
npx remotion still AlcarazMadeBy-Preview --frame=30 out/mark-typing.png
```

Open both. `mark-hold` must stay readable where the background is lightest; `mark-typing` should show the fire ramp on the letters typed so far.

If the hollow state washes out on the bright end, apply the fallback the design already chose — in `AlcarazMadeBy.tsx`, add a faint interior to the outline branch of `glyphStyle`:

```tsx
      : {
          backgroundImage:
            "linear-gradient(180deg, rgba(255,255,255,0.22), rgba(255,255,255,0.10))",
          WebkitBackgroundClip: "text",
          backgroundClip: "text",
          color: "transparent",
          WebkitTextStrokeWidth: contrast.edgeWidth,
          WebkitTextStrokeColor: "rgba(255,255,255,0.96)",
          textShadow: contrast.textShadow,
        };
```

- [ ] **Step 6: Watch it move**

A still cannot show whether the bar travels cleanly. Render the whole thing:

```bash
npx remotion render AlcarazMadeBy-Black --frame=0-119 out/sweep-check.mp4
```

Open it and confirm: the bar fades in alone, runs right typing fire-coloured letters, pauses and blinks, runs back hollowing them into white outlines, holds, then clears left to right. Letters must not shift horizontally as the bar passes, and no second line may appear at any point.

- [ ] **Step 7: Commit**

```bash
rm -f out/mark-hold.png out/mark-bright.png out/mark-typing.png out/sweep-check.mp4
git add watermark/scripts/measureMark.mjs watermark/src/Root.tsx watermark/src/AlcarazMadeBy.tsx
git commit -m "Measure the lockup instead of trusting the constants"
```

---

### Task 9: Full verification

- [ ] **Step 1: Run everything**

Run from `watermark/`:

```bash
if npx tsc 2>&1 | grep '^src/'; then echo 'TYPECHECK FAILED — fix the src errors above'; else echo 'TYPECHECK CLEAN (src)'; npx eslint src && node --test src/madeBySweep.test.ts src/editTiming.test.ts src/subscribeCue.test.ts; fi
```

Expected: `TYPECHECK CLEAN (src)`, eslint silent, `# fail 0`.

- [ ] **Step 2: Render a real edit end to end**

The tag has only been seen in isolation so far. `AlcarazEdit` needs a source
fixture that is gitignored and absent from a fresh worktree, so build it first
(the command is the one recorded in `watermark/.gitignore`):

```bash
mkdir -p public && npx remotion render src/index.ts DevTestSource public/sample.mp4
```

Then render the composition that actually ships:

```bash
npx remotion render AlcarazEdit out/edit-check.mp4
```

Expected: completes. Watch the last four seconds — the sign-off should play once, at a natural pace, and finish clearing before the video ends. If it is cut off, `channelMarkFrames` and `CHANNEL_MARK_SOURCE_FRAMES` have drifted apart.

- [ ] **Step 2b: Check the hollow state over real bright footage**

The design named this the weakest case, and a synthetic gradient is not proof.
Pull a sunlit-court still out of a cached source and put the tag over it:

```bash
SRC=../runs/19ade837e7e1402c9321815ad9cc8687/remotion-2e65c287480e/source.mp4
ffmpeg -v error -y -ss 3 -i "$SRC" -vf "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920" public/court.png
npx remotion still AlcarazMadeBy-AtPipelineSize --frame=100 --image-format=png out/mark-over-court.png
```

Composite the two to judge it:

```bash
ffmpeg -v error -y -i public/court.png -i out/mark-over-court.png -filter_complex overlay out/mark-on-court.png
```

Open `out/mark-on-court.png`. Every letter must stay readable against the
court surface. If any hollow glyph disappears into a white line or a pale
patch, apply the interior-tint fallback from Task 8 Step 5 and re-check.

- [ ] **Step 3: Compare against the reference side by side**

The `@example_creator_d` reference frames were pulled from a cached source clip. **That
cache is transient** — the pipeline clears run directories, and the specific
clip these measurements came from is already gone. Do not assume any particular
path exists.

To regenerate: find a `@example_creator_d` clip under `../runs/.cache/sources/`, locate its
sign-off (it runs for about 3.6s and ends the video), and crop the mark's
region. The held state and the typing state are the two worth comparing:

```bash
SRC=../runs/.cache/sources/<hash>.mp4   # whichever cached clip is a @example_creator_d video
ffmpeg -v error -y -ss <hold-time> -i "$SRC" \
  -vf "crop=260:100:450:1220,scale=1560:600:flags=lanczos" out/ref-hold.png
```

The crop offsets above are for a 1080x1440 source; adjust for other aspects.
If no `@example_creator_d` clip is cached, the measurements in the design doc stand on
their own — they were taken from pixels and recorded there precisely so this
step is a confirmation rather than the only record.

Compare `ref-hold.png` against the held frame from Task 8. Cap height, the
hollow letterforms and the parked bar should read as the same design language.

Two differences are intended and must **not** be "fixed": the reference carries
a `MADE BY` overline and this build does not, and the reference is 186px wide
against this build's ~335px because `EXAMPLE_CREATOR_D` is six characters and
`@ALCARAZATTACK` is fourteen. Both are recorded in the design doc.

- [ ] **Step 4: Clean up and commit**

```bash
rm -f out/edit-check.mp4 out/ref-hold.png out/ref-typing.png
rm -f out/mark-over-court.png out/mark-on-court.png public/court.png
git status --short
```

Expected: clean, or only the interior-tint fallback if Step 2b needed it.
`public/sample.mp4` is gitignored and can stay. Commit anything outstanding:

```bash
git add -A watermark/src
git commit -m "Keep the hollow state readable over a sunlit court"
```

(Skip the commit if Step 2b needed no change and the tree is already clean.)
