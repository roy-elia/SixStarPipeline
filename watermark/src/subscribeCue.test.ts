import assert from "node:assert/strict";
import test from "node:test";

import {
  SUBSCRIBE_CUE_SECONDS,
  subscribeCueFrames,
  subscribeCueStartFrame,
} from "./subscribeCue.ts";

const FPS = 60;
const THIRTY_SECONDS = 30 * FPS;

/**
 * The channel converted 8 subscribers from 27,571 views - 0.029%, against
 * 0.5-1.0% for a healthy Shorts channel - and subscribers gate both YouTube
 * monetization tiers. The edit carried a sign-off but never asked.
 */

test("the cue runs out exactly on the last frame of the edit", () => {
  // Retention runs 74-82%, so the viewers are still there at the end. Asking
  // any earlier spends the ask on a moment they were going to watch anyway.
  const cue = subscribeCueFrames(THIRTY_SECONDS, FPS);
  const start = subscribeCueStartFrame(THIRTY_SECONDS, cue, 0, 0);

  assert.equal(start + cue, THIRTY_SECONDS);
});

test("the cue is the configured length", () => {
  assert.equal(
    subscribeCueFrames(THIRTY_SECONDS, FPS),
    Math.round(SUBSCRIBE_CUE_SECONDS * FPS),
  );
});

test("the cue never shares the screen with the sign-off", () => {
  // Two overlays in the same corner read as clutter and neither one lands.
  const cue = subscribeCueFrames(THIRTY_SECONDS, FPS);
  const markFrames = 4 * FPS;
  const markStart = THIRTY_SECONDS - markFrames; // sign-off owns the ending

  const start = subscribeCueStartFrame(
    THIRTY_SECONDS,
    cue,
    markStart,
    markFrames,
  );

  assert.ok(start + cue <= markStart, `cue ${start}+${cue} overlaps ${markStart}`);
  assert.ok(start >= 0);
});

test("a sign-off early in the edit leaves the ending to the cue", () => {
  const cue = subscribeCueFrames(THIRTY_SECONDS, FPS);
  const start = subscribeCueStartFrame(THIRTY_SECONDS, cue, 0, 4 * FPS);

  assert.equal(start + cue, THIRTY_SECONDS);
});

test("an edit too short to hold both still shows the cue", () => {
  // Never drop the ask: a cramped ask converts better than an absent one.
  const duration = 3 * FPS;
  const cue = subscribeCueFrames(duration, FPS);
  const start = subscribeCueStartFrame(duration, cue, 0, duration);

  assert.ok(cue >= 1);
  assert.ok(start >= 0);
  assert.ok(start + cue <= duration);
});

test("the cue is clamped to an edit shorter than the cue itself", () => {
  const duration = Math.round(FPS);
  assert.equal(subscribeCueFrames(duration, FPS), duration);
});
