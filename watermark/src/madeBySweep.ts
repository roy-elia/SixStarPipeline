/**
 * Timeline for the AlcarazMadeBy sign-off tag.
 *
 * Kept free of React and Remotion imports, like editTiming.ts, so the rule
 * that decides where the bar is and what each letter looks like can be
 * exercised directly.
 *
 * One cursor drives the sweep itself. It runs out to the end of the handle
 * typing letters in, then runs back to the start hollowing them out, and every
 * letter reads its state off the cursor's position rather than tracking it
 * alongside — so through the sweep the bar and the letters cannot disagree
 * about how far it got. The final clear is the exception: the cursor is parked
 * at 0 for the whole of it and so cannot express how much has gone, which is
 * why the erase progress and the bar's fade are both computed from the frame.
 */

/** The channel handle this tag signs off with. */
export const CHANNEL_HANDLE = "@ALCARAZATTACK";

/**
 * Authored length, in frames of the 30fps timeline it is written against.
 *
 * This is also the length of the window AlcarazEdit gives it, which makes
 * channelMarkFrameScale exactly 1.0. The previous tag was authored at 195 and
 * shown in 120, so it always ran 1.6x fast and was never seen at its own pace.
 */
export const MADEBY_DURATION = 120;

/* --------------------------------------------------------------- timeline */
/** The bar has finished fading in, alone, and typing can start. */
export const BAR_IN_END = 8;
/** The last letter is on screen and the cursor has cleared it. */
export const TYPE_END = 47;
/** The cursor stops resting at the far end and starts back. */
export const HOLD_RIGHT_END = 57;
/** The cursor is home and every letter has been hollowed out. */
export const SWEEP_END = 94;
/** The lockup stops holding and starts clearing. */
export const HOLD_END = 107;

/** Clamped linear map; nothing here eases, so this is interpolate's rule. */
const clampMap = (
  input: number,
  [inFrom, inTo]: readonly [number, number],
  [outFrom, outTo]: readonly [number, number],
): number => {
  if (inTo === inFrom) {
    return outTo;
  }
  const t = Math.min(1, Math.max(0, (input - inFrom) / (inTo - inFrom)));
  return outFrom + (outTo - outFrom) * t;
};

/**
 * Where the bar is, in slot units: 0 is before every letter, n is past the
 * last one.
 */
export const cursorAt = (frame: number, n: number): number => {
  if (frame <= BAR_IN_END) {
    return 0;
  }
  if (frame <= TYPE_END) {
    return clampMap(frame, [BAR_IN_END, TYPE_END], [0, n]);
  }
  if (frame <= HOLD_RIGHT_END) {
    return n;
  }
  if (frame <= SWEEP_END) {
    return clampMap(frame, [HOLD_RIGHT_END, SWEEP_END], [n, 0]);
  }
  return 0;
};

/**
 * What a slot looks like.
 *
 * `solid` is the filled white the letters type in as, `outline` is the
 * hollowed-out white the tag settles into. The bar's outward trip fills; its
 * return trip hollows.
 */
export type SlotFill = "hidden" | "solid" | "outline";

export type SlotState = {
  fill: SlotFill;
  opacity: number;
};

/** Resolve what a single slot shows at the current frame. */
export const slotAt = (i: number, n: number, frame: number): SlotState => {
  // Clearing: slots go out left to right, collapsing toward the far edge.
  // The bar starts fading at the same moment, though it outlasts the first
  // letter by a few frames rather than going with it.
  if (frame > HOLD_END) {
    // Against the last rendered frame, not the duration: a duration is a count
    // of frames, so the last index is one less. Mapping to the count meant the
    // erase only completed on a frame the composition never draws, and the tag
    // cut with its final letter still on screen at full opacity.
    //
    // Known limitation, left alone: this endpoint assumes frameScale is 1, so
    // that the authored frames and the drawn frames are the same. Under a
    // shorter mark window the caller scales the frame up, and the last frame
    // actually drawn is MADEBY_DURATION - frameScale rather than
    // MADEBY_DURATION - 1 — the erase never reaches n and the tag hard-cuts
    // with its final letters still up. That needs a window under 120 frames,
    // i.e. an edit under four seconds; production edits run 20-45 seconds, so
    // it is unreachable. Fixing it properly would mean threading frameScale
    // into this module, which exists precisely to be free of the render's
    // parameters, for a case that cannot occur.
    const cleared = clampMap(frame, [HOLD_END, MADEBY_DURATION - 1], [0, n]);
    if (cleared >= i + 1) {
      return { fill: "hidden", opacity: 0 };
    }
    return { fill: "outline", opacity: clampMap(cleared, [i, i + 1], [1, 0]) };
  }

  const cursor = cursorAt(frame, n);

  // Sweeping back and holding: a slot hollows once the cursor has passed it
  // on the way home, and there is no path back to solid from here.
  if (frame > HOLD_RIGHT_END) {
    return cursor <= i
      ? { fill: "outline", opacity: 1 }
      : { fill: "solid", opacity: 1 };
  }

  // Typing out: a slot appears once the cursor has cleared its right edge.
  if (cursor <= i) {
    return { fill: "hidden", opacity: 0 };
  }
  return { fill: "solid", opacity: clampMap(cursor, [i, i + 1], [0, 1]) };
};

/** Frames per blink phase while the bar is parked. */
const BLINK_PERIOD = 7;
/** How far the bar dims on the off beat — a dip, not a disappearance. */
const BLINK_LOW = 0.25;

/**
 * Blink, counted from the moment the bar parked rather than from frame 0.
 *
 * Anchored to the park, every park opens lit, so the bar carries the full
 * brightness of the travel it just finished across the boundary. Counted from
 * frame 0 instead, whether a park opened lit or dim was an accident of the
 * boundary constant modulo the period — and the left-hand one opened dim, so
 * the bar snapped to a quarter brightness the frame after it got home.
 */
const blinkSince = (frame: number, parkedAt: number): number =>
  Math.floor((frame - parkedAt) / BLINK_PERIOD) % 2 === 0 ? 1 : BLINK_LOW;

/**
 * The bar: fades up alone, holds solid whenever it is moving, blinks at each
 * end of its trip, and fades out as the letters clear.
 */
export const barOpacityAt = (frame: number): number => {
  if (frame <= BAR_IN_END) {
    return clampMap(frame, [0, BAR_IN_END], [0, 1]);
  }
  if (frame <= TYPE_END) {
    return 1;
  }
  if (frame <= HOLD_RIGHT_END) {
    return blinkSince(frame, TYPE_END);
  }
  if (frame <= SWEEP_END) {
    return 1;
  }
  if (frame <= HOLD_END) {
    return blinkSince(frame, SWEEP_END);
  }
  // Fades from wherever the blink left it, rather than re-reading the blink
  // per frame: doing that let the bar brighten on its way out, popping at the
  // exact moment the tag should be settling.
  return (
    blinkSince(HOLD_END, SWEEP_END) *
    clampMap(frame, [HOLD_END, HOLD_END + 6], [1, 0])
  );
};

/**
 * The "MADE BY" overline, which arrives with the sweep-back.
 *
 * It is held out of the type-out entirely. Bringing it up alongside the bar's
 * fade-in would put two unrelated things on screen at once and read as two
 * arrivals; ramping it in over the return trip makes it part of the same
 * gesture, so the lockup reads as one thing settling rather than a second line
 * turning up on its own. By the time the sweep is home the overline is fully
 * up and the two lines have become one mark.
 *
 * Out again over the erase, on the same window the letters clear on, so the
 * whole lockup leaves together. The endpoint is the last drawn frame rather
 * than the duration, for the reason slotAt's clear spells out.
 */
export const madeByOpacityAt = (frame: number): number => {
  if (frame <= HOLD_RIGHT_END) {
    return 0;
  }
  if (frame <= SWEEP_END) {
    return clampMap(frame, [HOLD_RIGHT_END, SWEEP_END], [0, 1]);
  }
  if (frame <= HOLD_END) {
    return 1;
  }
  return clampMap(frame, [HOLD_END, MADEBY_DURATION - 1], [1, 0]);
};
