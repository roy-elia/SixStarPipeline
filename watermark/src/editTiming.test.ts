import assert from "node:assert/strict";
import test from "node:test";

import {
  CHANNEL_MARK_SECONDS,
  CHANNEL_MARK_SLOWEST_RATE,
  CHANNEL_MARK_SOURCE_FRAMES,
  channelMarkFrames,
  channelMarkFrameScale,
  channelMarkStartFrame,
  channelMarkTopOffset,
  planSegments,
  totalDurationInFrames,
} from "./editTiming.ts";
import type { AlcarazEditClip } from "./editTiming.ts";

const FPS = 60;

const clip = (
  startInSeconds: number,
  endInSeconds: number,
  playbackRate: number,
): AlcarazEditClip => ({
  startInSeconds,
  endInSeconds,
  overlayText: null,
  role: "primary",
  playbackRate,
});

/**
 * trimBefore/trimAfter also bound OffthreadVideo's internal Sequence, and that
 * Sequence's length is counted on the TIMELINE, not in source frames. So the
 * window has to span the segment's own durationInFrames: any shorter and the
 * video runs out and goes black before its parent Sequence ends. The source
 * actually consumed is durationInFrames * playbackRate, which is the clip's
 * own range — the wider window a slowed clip declares is never reached.
 */
const mediaWindow = (segment: {
  mediaTrimBeforeFrame: number;
  mediaTrimAfterFrame: number;
}) => segment.mediaTrimAfterFrame - segment.mediaTrimBeforeFrame;

test("the media window spans the segment's whole timeline length", () => {
  for (const rate of [0.5, 0.75, 1, 1.5, 2]) {
    const [segment] = planSegments([clip(3, 7, rate)], FPS);

    assert.equal(
      mediaWindow(segment),
      segment.durationInFrames,
      `rate ${rate} leaves the segment without media for its full length`,
    );
  }
});

test("a slowed segment keeps media for every frame it is on screen", () => {
  // Regression: deriving the endpoint from the clip's own end frame makes a
  // 0.5x segment blank out roughly a tenth of a second before it ends.
  const [segment] = planSegments([clip(3, 5, 0.5)], FPS);

  assert.equal(segment.durationInFrames, 240);
  assert.equal(mediaWindow(segment), 240);
  assert.ok(
    segment.mediaTrimAfterFrame > segment.endFrame,
    "a slowed segment needs the stretched endpoint, past its own end frame",
  );
});

test("consumes exactly the clip's own source range at every rate", () => {
  for (const rate of [0.5, 0.75, 1, 1.5, 2]) {
    const [segment] = planSegments([clip(3, 7, rate)], FPS);
    const sourceFrames = segment.endFrame - segment.startFrame;

    assert.equal(
      Math.round(segment.durationInFrames * segment.playbackRate),
      sourceFrames,
      `rate ${rate} does not play back the clip's own range`,
    );
  }
});

test("clamps playback rate into the supported range", () => {
  assert.equal(planSegments([clip(0, 2, 4)], FPS)[0].playbackRate, 2);
  assert.equal(planSegments([clip(0, 2, 0.1)], FPS)[0].playbackRate, 0.5);
});

test("the channel mark shows for exactly as long as the asset runs", () => {
  // 286 frames of a 60fps master, which is what this 60fps window holds. Not
  // written as 286: the point of the assertion is that the window and the
  // asset are the same length, and a literal would keep passing after one of
  // them moved.
  const assetFrames = Math.round(CHANNEL_MARK_SECONDS * FPS);

  assert.equal(channelMarkFrames(1950, FPS), assetFrames);
  assert.equal(channelMarkFrames(assetFrames, FPS), assetFrames);
  // ...and at that length it plays at its own pace.
  assert.equal(
    channelMarkFrameScale(Math.round(CHANNEL_MARK_SECONDS * 30)),
    1,
  );
});

test("the channel mark never outlives a shorter edit", () => {
  assert.equal(channelMarkFrames(120, FPS), 120);
  assert.equal(channelMarkFrames(1, FPS), 1);
});

test("the whole animation is fitted into however long the mark runs", () => {
  // A window of exactly the asset's own length plays it at its own pace
  // rather than squeezing it.
  assert.equal(channelMarkFrameScale(CHANNEL_MARK_SOURCE_FRAMES), 1);
  // Half the frames, so twice the speed: the erase still lands inside.
  assert.equal(channelMarkFrameScale(CHANNEL_MARK_SOURCE_FRAMES / 2), 2);
  // Degenerate windows must not divide by zero.
  assert.ok(Number.isFinite(channelMarkFrameScale(0)));
});

test("a window longer than the mark does not slow it past the floor", () => {
  // The cover path hands it whatever window the source's mark occupied. Twice
  // the length would otherwise halve the speed.
  assert.equal(
    channelMarkFrameScale(CHANNEL_MARK_SOURCE_FRAMES * 2),
    CHANNEL_MARK_SLOWEST_RATE,
  );
  // Just past the mark's own length it still stretches, because a sign-off
  // that ends a few frames early under a plate is worse than one 10% slower.
  assert.equal(
    channelMarkFrameScale(CHANNEL_MARK_SOURCE_FRAMES / 0.9),
    0.9,
  );
});

test("the channel mark sits above the bottom letterbox bar", () => {
  // A 1080x1440 source inside 1080x1920 leaves a 240px bar top and bottom, so
  // the picture ends at y=1680. A 76px-tall mark padded 40px off the bar has
  // to start at 1564 and end at 1640 — inside the picture, never on the black.
  const offset = channelMarkTopOffset(240, 1920, 76, "bottom");

  assert.equal(offset, 1564);
  assert.ok(offset + 76 <= 1920 - 240, "mark overruns the bottom bar");
});

test("the channel mark stays on screen when the source fills the frame", () => {
  const offset = channelMarkTopOffset(0, 1920, 76, "bottom");

  assert.equal(offset, 1804);
  assert.ok(offset + 76 <= 1920);
});

test("the channel mark can anchor to the top instead", () => {
  // Same geometry, other end: below the top bar rather than above the bottom.
  const offset = channelMarkTopOffset(240, 1920, 76, "top");

  assert.equal(offset, 280);
  assert.ok(offset >= 240, "mark sits on the top bar");
});

test("both anchors keep the mark inside the picture at any bar height", () => {
  for (const bar of [0, 90, 240, 285, 657]) {
    for (const anchor of ["top", "bottom"] as const) {
      const offset = channelMarkTopOffset(bar, 1920, 76, anchor);

      assert.ok(offset >= bar, `${anchor} at bar ${bar} starts on the black`);
      assert.ok(
        offset + 76 <= 1920 - bar,
        `${anchor} at bar ${bar} ends on the black`,
      );
    }
  }
});

test("the channel mark starts at the quiet moment it is given", () => {
  // 1950-frame edit, 390-frame tag: a start of 900 is left alone.
  assert.equal(channelMarkStartFrame(900, 390, 1950), 900);
});

test("the channel mark is pulled back so its animation always completes", () => {
  // Starting 200 frames from the end would strand the erase, so it is pulled
  // back to leave the tag its full length.
  assert.equal(channelMarkStartFrame(1800, 390, 1950), 1560);
  // An edit shorter than the tag simply starts at zero.
  assert.equal(channelMarkStartFrame(100, 390, 300), 0);
  assert.equal(channelMarkStartFrame(-50, 390, 1950), 0);
});

test("summed segment durations equal the composition duration", () => {
  const segments = planSegments(
    [clip(0, 2, 1), clip(2, 3.5, 0.5), clip(10, 12.25, 2)],
    FPS,
  );

  assert.equal(
    totalDurationInFrames(segments),
    segments.reduce((sum, s) => sum + s.durationInFrames, 0),
  );
  assert.equal(totalDurationInFrames(segments), 120 + 180 + 68);
});
