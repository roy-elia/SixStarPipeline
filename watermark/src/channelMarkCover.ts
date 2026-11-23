/**
 * Where the channel mark goes when it is standing in for a source mark.
 *
 * The rectangle arrives in the composition's own 1080x1920 space, because that
 * is the space the detector reports in and the renderer never leaves. Nothing
 * here rescales. If that ever stops being true the mark lands somewhere else
 * silently, which is the same failure the crop mapping warns about in
 * `_crop_clearing_source_marks`.
 */

export type ChannelMarkCover = {
  x: number;
  y: number;
  width: number;
  height: number;
  startInSeconds: number;
  endInSeconds: number;
  /** Whether a plate is owed under the mark to hide an imperfect repair. */
  opaque: boolean;
};

export type CoverPlacement = {
  left: number;
  top: number;
  width: number;
  height: number;
};

/**
 * Place a mark of `markWidth` x `markHeight` on the covered rectangle.
 *
 * A mark taller than the rectangle is pinned to its top rather than centred, so
 * it can never ride up off the area it is there to hide.
 *
 * A mark *wider* than the rectangle is pinned to its left edge, for the same
 * reason in the other axis. The rectangle is exactly the area that was cleared,
 * and our handle is not the length of the one we removed - @ALCARAZATTACK is a
 * 444px lockup standing in for @example_creator_d's 275px. Centring the wider mark on the
 * narrower rectangle hangs 85px of it off *each* side, and the left side is
 * where the removed mark's own neighbours live: the source creator laid their
 * scorebug out immediately left of their sign-off, so that is precisely the
 * direction with something in it. Measured on FakeYtId003: the detector reports
 * a cover at x=401 w=282, centring puts our band at 320 and the first letter
 * lands on the scoreboard's "4"; pinning left puts it at 401, our bar parks
 * within 10px of where theirs did, and the overhang falls right into empty
 * court.
 *
 * Nothing is clipped either way - the mark is drawn inside a box of this size
 * and the box only decides where its centre falls.
 */
export const coverPlacement = (
  cover: ChannelMarkCover,
  markHeight: number,
  markWidth: number = 0,
): CoverPlacement => ({
  left: cover.x,
  top: cover.y + Math.max(0, (cover.height - markHeight) / 2),
  width: Math.max(cover.width, markWidth),
  height: cover.height,
});

/**
 * The cover's window in whole frames.
 *
 * Rounded outward at both ends. A plate that starts a frame late shows the
 * damage it exists to hide, and a frame of the mark outstaying the one it
 * replaced costs nothing.
 */
export const coverWindowInFrames = (
  cover: ChannelMarkCover,
  fps: number,
): { from: number; durationInFrames: number } => {
  const from = Math.max(0, Math.floor(cover.startInSeconds * fps));
  const until = Math.ceil(cover.endInSeconds * fps);
  return { from, durationInFrames: Math.max(1, until - from) };
};
