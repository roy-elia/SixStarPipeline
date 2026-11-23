import assert from "node:assert/strict";
import test from "node:test";

import { analysisCalloutStartFrame } from "./analysisTiming.ts";

test("analysis callout prefers the middle when it is free", () => {
  assert.equal(
    analysisCalloutStartFrame(900, 60, [{ start: 0, duration: 30 }]),
    420,
  );
});

test("analysis callout moves out of branding windows", () => {
  const start = analysisCalloutStartFrame(900, 60, [
    { start: 0, duration: 40 },
    { start: 390, duration: 120 },
    { start: 720, duration: 90 },
  ]);
  assert.equal(start, 510);
});

test("analysis callout is omitted when no safe gap remains", () => {
  assert.equal(
    analysisCalloutStartFrame(90, 60, [{ start: 0, duration: 90 }]),
    null,
  );
});
