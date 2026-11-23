/**
 * Frame planning for the subscribe cue.
 *
 * Kept free of React and Remotion imports, like editTiming, so the placement
 * rules can be exercised without a renderer.
 *
 * Why this exists: the channel converted 8 subscribers from 27,571 views —
 * 0.029%, where a healthy Shorts channel runs 0.5–1.0% — and subscribers gate
 * both YouTube monetization tiers. The edit already carried an
 * "@ALCARAZATTACK" sign-off, so the brand was present; nothing ever asked.
 */

/**
 * Seconds the cue is on screen.
 *
 * Long enough to read and act on, short enough that it cannot become the
 * reason someone swipes. The edit ends on the point rather than on a slowed
 * repeat, so this rides the ending it already has instead of extending it —
 * a Short that grows to make room for an ask loses more than the ask returns.
 */
export const SUBSCRIBE_CUE_SECONDS = 2.5;

/** Gap between the letterbox bar and the near edge of the cue. */
export const SUBSCRIBE_CUE_PADDING = 40;

/**
 * Frames the cue is mounted for, or the whole edit when it is shorter.
 */
export const subscribeCueFrames = (
  compositionDurationInFrames: number,
  fps: number,
): number =>
  Math.max(
    1,
    Math.min(
      Math.round(SUBSCRIBE_CUE_SECONDS * fps),
      Math.max(1, compositionDurationInFrames),
    ),
  );

/**
 * Where the cue starts.
 *
 * It wants the ending, because retention runs 74–82% and the ask is worth most
 * where the viewer still is. The one thing it will give that up for is the
 * sign-off: two overlays in the same seconds read as clutter and neither
 * lands, so when the tag owns the ending the cue steps in front of it rather
 * than on top of it.
 *
 * On an edit too short to separate them the cue is pinned to frame 0 and
 * allowed to sit under the tag. A cramped ask still converts better than no
 * ask, and dropping it would quietly restore exactly the behaviour this
 * module exists to fix.
 */
export const subscribeCueStartFrame = (
  compositionDurationInFrames: number,
  cueDurationInFrames: number,
  markStartFrame: number,
  markDurationInFrames: number,
): number => {
  const duration = Math.max(1, Math.round(compositionDurationInFrames));
  const cue = Math.max(1, Math.round(cueDurationInFrames));
  const flushToEnd = duration - cue;
  const markStart = Math.max(0, Math.round(markStartFrame));
  const markEnd = markStart + Math.max(0, Math.round(markDurationInFrames));

  const overlapsTheMark = markStart < flushToEnd + cue && flushToEnd < markEnd;
  const start = overlapsTheMark ? markStart - cue : flushToEnd;

  return Math.max(0, Math.min(start, duration - cue));
};
