import assert from "node:assert/strict";
import test from "node:test";

import { coverPlacement, coverWindowInFrames } from "./channelMarkCover.ts";
import type { ChannelMarkCover } from "./channelMarkCover.ts";

const cover: ChannelMarkCover = {
  x: 820,
  y: 1700,
  width: 240,
  height: 120,
  startInSeconds: 1.0,
  endInSeconds: 6.0,
  opaque: true,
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

test("the window is converted to whole frames covering both ends", () => {
  const window = coverWindowInFrames(cover, 30);

  assert.equal(window.from, 30);
  assert.equal(window.durationInFrames, 150);
});

test("a partial frame at either end is still covered", () => {
  const window = coverWindowInFrames(
    { ...cover, startInSeconds: 1.02, endInSeconds: 5.99 },
    30,
  );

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


/**
 * The cover is sized for the mark that was removed, and ours is a different
 * length. See coverPlacement's own note for why the overhang goes right.
 */
const narrowCover: ChannelMarkCover = {
  x: 401,
  y: 1438,
  width: 282,
  height: 112,
  startInSeconds: 14.55,
  endInSeconds: 19.19,
  opaque: false,
};

/** The band is centred in the returned box, so this is where it lands. */
const bandLeftOf = (
  placement: { left: number; width: number },
  bandWidth: number,
): number => placement.left + placement.width / 2 - bandWidth / 2;

test("a mark wider than the cover is pinned to its left edge", () => {
  const bandWidth = 443.6;
  const placement = coverPlacement(narrowCover, 96.4, bandWidth);
  assert.ok(
    Math.abs(bandLeftOf(placement, bandWidth) - narrowCover.x) < 1e-6,
    "the band must start on the covered rectangle, not 85px left of it",
  );
});

test("a mark narrower than the cover stays centred", () => {
  const placement = coverPlacement(narrowCover, 96.4, 100);
  assert.equal(placement.width, narrowCover.width);
  assert.ok(
    Math.abs(
      bandLeftOf(placement, 100) - (narrowCover.x + (narrowCover.width - 100) / 2),
    ) < 1e-6,
  );
});

test("omitting the width keeps the previous behaviour", () => {
  assert.deepEqual(coverPlacement(narrowCover, 96.4), {
    left: narrowCover.x,
    top: narrowCover.y + (narrowCover.height - 96.4) / 2,
    width: narrowCover.width,
    height: narrowCover.height,
  });
});
