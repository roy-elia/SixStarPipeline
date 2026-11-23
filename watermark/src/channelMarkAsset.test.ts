import assert from "node:assert/strict";
import test from "node:test";

import {
  MARK_ASSET_FPS,
  MARK_ASSET_FRAMES,
  MARK_ASSET_HEIGHT,
  MARK_ASSET_WIDTH,
  MARK_ASSET_TIMELINE_FRAMES,
  MARK_BAND_LEFT,
  MARK_BAND_TOP,
  MARK_ZOOM,
  markPlacement,
} from "./channelMarkAsset.ts";

const CANVAS = 1080;

test("the asset's length converts to whole frames of the edit's timeline", () => {
  // 286 at 60fps is 4.766s, which is 143 frames at 30. Asserted against the
  // arithmetic rather than the literal so a re-render of the master with a
  // different length cannot pass this by leaving the constant behind.
  assert.equal(
    MARK_ASSET_TIMELINE_FRAMES,
    Math.round((MARK_ASSET_FRAMES / MARK_ASSET_FPS) * 30),
  );
  assert.equal(MARK_ASSET_TIMELINE_FRAMES, 143);
});

test("the band lands at the width the asset's notes ask for", () => {
  const mark = markPlacement(CANVAS);

  // The notes say 42-45% of frame width at a Resolve zoom of 0.62. The zoom is
  // the figure that was checked on screen, and it puts the band at 41% - so
  // this is the check that the two readings still agree to within a point.
  const share = mark.bandWidth / CANVAS;
  assert.ok(
    share > 0.40 && share < 0.46,
    `band is ${(share * 100).toFixed(1)}% of frame width, outside 40-46%`,
  );
});

test("the band is a strip, not the whole 9:16 canvas", () => {
  const mark = markPlacement(CANVAS);

  // The asset renders on a full portrait canvas and the mark occupies a band
  // across the middle of it. If this ever inverts, the layout above is
  // positioning a 1190px-tall box against the letterbox bar and the mark ends
  // up off the picture entirely.
  assert.ok(mark.bandHeight < mark.clipHeight / 8);
  assert.equal(mark.clipWidth, CANVAS * MARK_ZOOM);
});

test("the offsets bring the band's own corner to the box's corner", () => {
  const mark = markPlacement(CANVAS);

  // This is the whole trick: the video is positioned by its canvas but has to
  // line up by its band. Getting the sign wrong here still renders - it just
  // puts a transparent corner of the asset where the mark should be.
  assert.ok(Math.abs(mark.clipLeft + MARK_BAND_LEFT * mark.clipWidth) < 1e-9);
  assert.ok(Math.abs(mark.clipTop + MARK_BAND_TOP * mark.clipHeight) < 1e-9);
  assert.ok(mark.clipLeft < 0 && mark.clipTop < 0);
});

test("placement scales with the canvas rather than assuming 1080", () => {
  const small = markPlacement(CANVAS);
  const large = markPlacement(CANVAS * 2);

  assert.equal(large.bandWidth, small.bandWidth * 2);
  assert.equal(large.bandHeight, small.bandHeight * 2);
  assert.equal(large.clipTop, small.clipTop * 2);
});

test("the drawn clip keeps the master's aspect ratio", () => {
  const mark = markPlacement(CANVAS);

  // Anything else stretches the wordmark, which is the one distortion nobody
  // would read as a rendering fault - it just looks like a different font.
  assert.ok(
    Math.abs(
      mark.clipHeight / mark.clipWidth - MARK_ASSET_HEIGHT / MARK_ASSET_WIDTH,
    ) < 1e-9,
  );
});
