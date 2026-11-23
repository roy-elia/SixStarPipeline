/**
 * Integer frame planning for AlcarazEdit.
 *
 * Kept free of React and Remotion imports so the arithmetic that decides how
 * much source each segment reads can be exercised directly, without a renderer.
 */

import { MARK_ASSET_TIMELINE_FRAMES } from "./channelMarkAsset.ts";

export type AlcarazEditClip = {
  /** Clip start time in seconds within the source video. */
  startInSeconds: number;
  /** Clip end time in seconds within the source video. */
  endInSeconds: number;
  /** Optional burned-in text shown during this clip. */
  overlayText: string | null;
  /** Typed editorial treatment; replay labels never alter source geometry. */
  role: "primary" | "replay";
  /** Source playback speed; replay emphasis may be slower than real time. */
  playbackRate: number;
};

export type Segment = {
  startFrame: number;
  endFrame: number;
  mediaTrimBeforeFrame: number;
  mediaTrimAfterFrame: number;
  durationInFrames: number;
  overlayText: string | null;
  role: "primary" | "replay";
  playbackRate: number;
};

/**
 * Round each endpoint to an integer frame (not the duration) so the summed
 * segment durations exactly equal the composition duration — no drift.
 */
export const planSegments = (
  clips: AlcarazEditClip[],
  fps: number,
): Segment[] =>
  clips.map((clip) => {
    const startFrame = Math.round(clip.startInSeconds * fps);
    const endFrame = Math.round(clip.endInSeconds * fps);
    const sourceDurationInFrames = Math.max(1, endFrame - startFrame);
    const playbackRate = Math.min(2, Math.max(0.5, clip.playbackRate));
    const durationInFrames = Math.max(
      1,
      Math.round(sourceDurationInFrames / playbackRate),
    );
    return {
      startFrame,
      endFrame,
      // trimBefore is a source offset, but the pair also bounds OffthreadVideo's
      // internal Sequence, whose length is measured on the timeline. A slowed
      // segment therefore needs the stretched endpoint: setting this to the
      // clip's own endFrame makes the video run out and go black before its
      // parent Sequence ends (verified by render — a 0.5x segment blanked ~0.1s
      // early). The source consumed is still durationInFrames * playbackRate,
      // which is exactly the clip's own window.
      mediaTrimBeforeFrame: startFrame,
      mediaTrimAfterFrame: startFrame + durationInFrames,
      durationInFrames,
      overlayText: clip.overlayText,
      role: clip.role,
      playbackRate,
    };
  });

export const totalDurationInFrames = (segments: Segment[]): number =>
  segments.reduce((sum, segment) => sum + segment.durationInFrames, 0);

/* ----------------------------------------------------------- channel mark */
/**
 * Length of the sign-off, in frames of the 30fps timeline the edit is planned
 * against: bar in, type out, sweep back, hold, clear.
 *
 * Imported rather than restated, because the two have to be equal: if this
 * drifts from the mark's own length, channelMarkFrameScale silently stops
 * being 1.0 and the mark plays at a speed nobody chose. An earlier tag was
 * authored at 195 frames and shown in 120, and so was only ever seen running
 * 1.6x fast. The coupling is the import, not a comment.
 *
 * It used to import the drawn tag's own timeline. It now imports the finished
 * asset's length, which is the same claim about a different artefact: 286
 * frames at 60fps, so 143 here.
 */
export const CHANNEL_MARK_SOURCE_FRAMES = MARK_ASSET_TIMELINE_FRAMES;
/**
 * Seconds the mark is on screen.
 *
 * Derived rather than chosen, so the window is exactly as long as the thing
 * that plays in it and channelMarkFrameScale comes out at 1.0. It was a flat 4
 * while the tag was drawn to fit whatever it was given; the asset has a length
 * of its own and 4.767 is it.
 */
export const CHANNEL_MARK_SECONDS = CHANNEL_MARK_SOURCE_FRAMES / 30;
/** Gap between the letterbox bar and the near edge of the tag. */
export const CHANNEL_MARK_TOP_PADDING = 40;

/** Which edge of the picture the tag is anchored to. */
export type ChannelMarkAnchor = "top" | "bottom";

/**
 * The rate the mark plays at, so its whole animation lands inside its window.
 *
 * The animation has a fixed length, so fitting it into a window means scaling
 * by however many frames that window has — all of it must land inside or the
 * clear never completes. A window of exactly the authored length gives 1; the
 * same seconds at 60fps give 0.5. Derived, so the mark stays intact on either.
 *
 * Floored, because the mark can now be handed a window LONGER than itself. On
 * the cover path the window is whatever the source's mark occupied, and that
 * is not our animation's length — stretching to fill a window half again as
 * long would have the sign-off crawl. Past the floor it simply finishes early
 * and the plate underneath carries the remaining frames, which is what the
 * plate is there for.
 */
export const CHANNEL_MARK_SLOWEST_RATE = 0.75;

export const channelMarkFrameScale = (
  markDurationInFrames: number,
): number =>
  markDurationInFrames > 0
    ? Math.max(
        CHANNEL_MARK_SLOWEST_RATE,
        CHANNEL_MARK_SOURCE_FRAMES / markDurationInFrames,
      )
    : 1;

/**
 * Frames the tag is mounted for, or the whole edit when it is shorter.
 */
export const channelMarkFrames = (
  compositionDurationInFrames: number,
  fps: number,
): number =>
  Math.max(
    1,
    Math.min(
      Math.round(CHANNEL_MARK_SECONDS * fps),
      compositionDurationInFrames,
    ),
  );

/**
 * Distance from the top of the canvas to the top of the tag, anchoring it to
 * the BOTTOM of the picture.
 *
 * Derived from the measured bar rather than a fixed y, so the tag lands inside
 * the picture on every source aspect: a hardcoded offset sits on the black as
 * soon as the bar height changes.
 */
export const channelMarkTopOffset = (
  letterboxHeight: number,
  canvasHeight: number,
  markHeight: number,
  anchor: ChannelMarkAnchor,
): number => {
  const bar = Math.max(0, letterboxHeight);
  if (anchor === "top") {
    return bar + CHANNEL_MARK_TOP_PADDING;
  }
  return Math.max(bar, canvasHeight - bar - CHANNEL_MARK_TOP_PADDING - markHeight);
};

/**
 * Where the tag starts, given the quiet moment chosen for it.
 *
 * Pulled back from the end when it would not otherwise finish, because a tag
 * cut off mid-erase looks like a glitch rather than a sign-off.
 */
export const channelMarkStartFrame = (
  requestedStartFrame: number,
  markDurationInFrames: number,
  compositionDurationInFrames: number,
): number =>
  Math.max(
    0,
    Math.min(
      Math.round(requestedStartFrame),
      compositionDurationInFrames - markDurationInFrames,
    ),
  );
