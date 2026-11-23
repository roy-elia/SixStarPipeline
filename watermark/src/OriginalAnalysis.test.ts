import assert from "node:assert/strict";
import test from "node:test";

import {
  ORIGINAL_ANALYSIS_FPS,
  originalAnalysisDurationInFrames,
} from "./originalAnalysisTiming.ts";

test("original analysis duration is derived at the composition frame rate", () => {
  assert.equal(originalAnalysisDurationInFrames(60), 60 * ORIGINAL_ANALYSIS_FPS);
  assert.equal(originalAnalysisDurationInFrames(90), 90 * ORIGINAL_ANALYSIS_FPS);
});

test("original analysis rejects durations outside the approved series", () => {
  assert.throws(() => originalAnalysisDurationInFrames(59.99));
  assert.throws(() => originalAnalysisDurationInFrames(90.01));
});
