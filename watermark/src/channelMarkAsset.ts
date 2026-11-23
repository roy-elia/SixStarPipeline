/**
 * The sign-off as a finished asset, and where it sits on the picture.
 *
 * The tag used to be drawn here, glyph by glyph, from `AlcarazMadeBy`. It is
 * now a ProRes 4444 master built in Fusion — `AlcarazAttack_watermark_ALPHA.mov`
 * beside this project, with `READ_ME_watermark.md` for how it was made — and a
 * VP9/alpha cut of that master is what the edit composites. `AlcarazMadeBy`
 * stays in the repo because Root still renders it as the standalone
 * black/green/alpha files, but nothing the pipeline ships goes through it.
 *
 * Kept free of React and Remotion imports, like editTiming, so the arithmetic
 * that decides where the mark lands can be exercised without a renderer.
 *
 * Every figure below was measured off the asset's own alpha channel rather
 * than read off the composition, because the composition is a Fusion file this
 * project cannot open and the alpha is the thing that actually gets drawn.
 */

/** Canvas the master renders on. Resolve Free will not exceed 2160 either way. */
export const MARK_ASSET_WIDTH = 1215;
export const MARK_ASSET_HEIGHT = 2160;

/** Length of the master, in its own frames and its own rate. */
export const MARK_ASSET_FRAMES = 286;
export const MARK_ASSET_FPS = 60;

/**
 * The same length in frames of the 30fps timeline the edit is planned on.
 *
 * 286 at 60 is 4.767 seconds, which is 143 frames here. Rounded once, on
 * purpose: the edit plans in whole frames, and letting each caller round a
 * float would put the window a frame either side of the asset depending on who
 * asked.
 */
export const MARK_ASSET_TIMELINE_FRAMES = Math.round(
  (MARK_ASSET_FRAMES / MARK_ASSET_FPS) * 30,
);

/**
 * The band the mark occupies inside that canvas, as fractions of it.
 *
 * Most of the asset is empty: the lockup is a strip across the middle and the
 * rest is transparent, because the comp renders on a full 9:16 canvas. These
 * are the union of every lit pixel across all 286 frames — so the travelling
 * bar's whole path is inside it — at an alpha of 5%, which is where the glow
 * stops reading. The band is insensitive to that choice: taking 1%, 10%, 25%
 * or 50% instead moves the height by at most 20px in 2160 and the centre by
 * less than a thousandth.
 *
 * Layout is the only thing these drive. Nothing is clipped to them, so a
 * threshold that cuts a faint fringe costs a fringe of glow no one can see,
 * not a hard edge.
 */
export const MARK_BAND_LEFT = 206 / MARK_ASSET_WIDTH;
export const MARK_BAND_TOP = 949 / MARK_ASSET_HEIGHT;
export const MARK_BAND_WIDTH = 805 / MARK_ASSET_WIDTH;
export const MARK_BAND_HEIGHT = 175 / MARK_ASSET_HEIGHT;

/**
 * How wide the asset is drawn, as a fraction of the canvas it is drawn on.
 *
 * This is the Transform zoom the mark was designed against in Resolve, where
 * 1.0 fills the frame — 1215x2160 scales to 1080x1920 exactly, so the two
 * agree on what "full width" means and the number carries across unchanged.
 *
 * 0.62 puts the band at 41% of frame width, which is what the asset's notes
 * ask for. They also give 31% as the floor below which the outline phase stops
 * reading, and pair it with a zoom of 0.58 — those two cannot both be right,
 * since 0.58 lands at 38%, and the zoom is the figure that was checked on
 * screen. Read the floor as the 41% here having about a quarter of its width
 * to give before the mark stops being legible.
 */
export const MARK_ZOOM = 0.62;

export type MarkPlacement = {
  /** The visible band: what the rest of the layout positions and centres. */
  bandWidth: number;
  bandHeight: number;
  /** The whole asset, most of which is transparent margin around the band. */
  clipWidth: number;
  clipHeight: number;
  /** Where to put the asset so its band fills a box of bandWidth x bandHeight. */
  clipLeft: number;
  clipTop: number;
};

/**
 * Resolve the asset's geometry against the canvas it is being drawn on.
 *
 * The offsets are negative: the asset hangs out of its box on all four sides,
 * because the box is the band and the band is a strip in the middle of a full
 * 9:16 canvas. That overhang is transparent, so nothing has to clip it — and
 * nothing should, because clipping to the measured band would cut the glow at
 * exactly the edge where it is still faintly visible.
 */
export const markPlacement = (canvasWidth: number): MarkPlacement => {
  const clipWidth = canvasWidth * MARK_ZOOM;
  const clipHeight = (clipWidth * MARK_ASSET_HEIGHT) / MARK_ASSET_WIDTH;
  return {
    bandWidth: clipWidth * MARK_BAND_WIDTH,
    bandHeight: clipHeight * MARK_BAND_HEIGHT,
    clipWidth,
    clipHeight,
    clipLeft: -clipWidth * MARK_BAND_LEFT,
    clipTop: -clipHeight * MARK_BAND_TOP,
  };
};
