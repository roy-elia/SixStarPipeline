import assert from "node:assert/strict";
import test from "node:test";

import {
  BAR_IN_END,
  CHANNEL_HANDLE,
  HOLD_END,
  HOLD_RIGHT_END,
  MADEBY_DURATION,
  SWEEP_END,
  TYPE_END,
  barOpacityAt,
  cursorAt,
  madeByOpacityAt,
  slotAt,
} from "./madeBySweep.ts";

const N = CHANNEL_HANDLE.length;

/** The last frame a durationInFrames={MADEBY_DURATION} composition draws. */
const LAST_FRAME = MADEBY_DURATION - 1;

const everyFrame = (): number[] =>
  Array.from({ length: MADEBY_DURATION }, (_, frame) => frame);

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

const fillsAt = (frame: number): string[] =>
  Array.from({ length: N }, (_, i) => slotAt(i, N, frame).fill);

test("nothing is on screen before the first letter is typed", () => {
  for (const fill of fillsAt(BAR_IN_END)) {
    assert.equal(fill, "hidden");
  }
});

test("typing out fills letters in, left to right", () => {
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
  for (const fill of fillsAt(LAST_FRAME)) {
    assert.equal(fill, "hidden");
  }
});

test("every slot reports a usable state at every frame", () => {
  // Only that the state is renderable: a fill the component knows how to draw
  // and an opacity it can hand to CSS. It says nothing about which glyph lands
  // where — the component indexes CHANNEL_HANDLE by slot, so a slot cannot
  // render another slot's character, and the contiguity properties below are
  // what keep the run of visible slots from reading as a misspelt handle.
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

test("erasing clears from the left, never leaving a hole", () => {
  for (let frame = HOLD_END; frame <= LAST_FRAME; frame++) {
    const hidden = Array.from(
      { length: N },
      (_, i) => slotAt(i, N, frame).fill === "hidden",
    );
    const lastHidden = hidden.lastIndexOf(true);
    for (let i = 0; i <= lastHidden; i++) {
      assert.ok(
        hidden[i],
        `frame ${frame} cleared slot ${lastHidden} while slot ${i} was still up`,
      );
    }
  }
});

test("the sweep hollows a suffix, never a letter out of turn", () => {
  for (let frame = HOLD_RIGHT_END; frame <= SWEEP_END; frame++) {
    const outlined = Array.from(
      { length: N },
      (_, i) => slotAt(i, N, frame).fill === "outline",
    );
    const first = outlined.indexOf(true);
    if (first === -1) {
      continue;
    }
    for (let i = first; i < N; i++) {
      assert.ok(
        outlined[i],
        `frame ${frame} hollowed slot ${first} but left slot ${i} solid`,
      );
    }
  }
});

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
  const parks = [
    ["the far end", TYPE_END + 1, HOLD_RIGHT_END],
    ["home", SWEEP_END + 1, HOLD_END],
  ] as const;
  for (const [where, from, to] of parks) {
    let sawDip = false;
    for (let frame = from; frame <= to; frame++) {
      const opacity = barOpacityAt(frame);
      assert.ok(
        opacity > 0,
        `the bar went fully out at frame ${frame}, parked at ${where}`,
      );
      if (opacity < 1) {
        sawDip = true;
      }
    }
    assert.ok(sawDip, `the bar never blinked while parked at ${where}`);
  }
});

test("the bar carries its brightness into the park it just travelled to", () => {
  // It used to snap from full to a quarter the frame after it got home.
  assert.equal(barOpacityAt(SWEEP_END + 1), barOpacityAt(SWEEP_END));
});

test("the bar only ever dims once it starts clearing", () => {
  // It used to brighten on its way out, popping as the tag settled.
  for (let frame = HOLD_END; frame < LAST_FRAME; frame++) {
    assert.ok(
      barOpacityAt(frame + 1) <= barOpacityAt(frame),
      `the bar brightened between frames ${frame} and ${frame + 1}`,
    );
  }
});

test("the overline is absent until the sweep starts back", () => {
  // It rides in on the return trip; anything earlier is a second arrival.
  for (let frame = 0; frame <= HOLD_RIGHT_END; frame++) {
    assert.equal(
      madeByOpacityAt(frame),
      0,
      `the overline was already up at frame ${frame}`,
    );
  }
});

test("the overline is fully up from the sweep landing through the hold", () => {
  for (let frame = SWEEP_END; frame <= HOLD_END; frame++) {
    assert.equal(
      madeByOpacityAt(frame),
      1,
      `the overline was not fully up at frame ${frame}`,
    );
  }
});

test("the overline only brightens while the sweep comes home", () => {
  for (let frame = HOLD_RIGHT_END; frame < SWEEP_END; frame++) {
    assert.ok(
      madeByOpacityAt(frame + 1) >= madeByOpacityAt(frame),
      `the overline dimmed between frames ${frame} and ${frame + 1}`,
    );
  }
});

test("the overline is gone by the last frame the tag draws", () => {
  // Against the last drawn frame, not the duration: a tag that only finishes
  // clearing on a frame nobody renders hard-cuts with its overline still up.
  assert.equal(madeByOpacityAt(LAST_FRAME), 0);
});

test("the overline reports a usable opacity at every drawn frame", () => {
  for (const frame of everyFrame()) {
    const opacity = madeByOpacityAt(frame);
    assert.ok(
      opacity >= 0 && opacity <= 1,
      `frame ${frame} put the overline at ${opacity}, outside [0, 1]`,
    );
  }
});
