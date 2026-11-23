import React from "react";
import { AbsoluteFill, useCurrentFrame } from "remotion";
import { loadFont as loadOrbitron } from "@remotion/google-fonts/Orbitron";

import {
  CHANNEL_HANDLE,
  barOpacityAt,
  cursorAt,
  madeByOpacityAt,
  slotAt,
} from "./madeBySweep.ts";

/**
 * AlcarazMadeBy — the "@ALCARAZATTACK" sign-off, rebuilt against the mark on
 * @example_creator_d.
 *
 * A single bar does the work. It fades in alone, runs out to the end of the
 * handle typing letters in behind it, then runs back to the start hollowing
 * each letter into a white outline as it passes, and the handle clears left to
 * right. A "MADE BY" overline rides in on the return trip, so the second line
 * arrives as part of the sweep settling rather than as its own entrance.
 *
 * White throughout, as the reference is. The channel's fire ramp was worn here
 * for a while and in motion it read as a different mark entirely; colour now
 * belongs to the cinematic intro alone.
 *
 * Geometry is expressed against cap height rather than font size, because cap
 * height is what a viewer compares between two marks. Orbitron caps are
 * exactly 0.72 em, so a 24px cap — the reference's — is a 33.33px font.
 *
 * Fully deterministic, no CSS animation, alpha-ready.
 */

/**
 * Orbitron, for its flat-topped A, straight-legged R and square-bowled P — the
 * wide squared face the reference is set in. Chakra Petch, which this replaced,
 * has a pointed A and is too narrow to read as the same mark.
 *
 * The family ships normal only, at every weight; there is no italic face to
 * load. The reference's slant is asked for with `fontStyle` on the row and
 * Chrome synthesizes the oblique, which is checked on a rendered still rather
 * than assumed.
 */
const orbitron = loadOrbitron("normal", { weights: ["700", "800"] });

// Re-exported so Root.tsx can length its compositions off the tag itself
// rather than reaching past the component into the timing module. Written as a
// re-export rather than an import because nothing in this file reads it, and
// `noUnusedLocals` would reject importing it just to pass it on.
export { MADEBY_DURATION } from "./madeBySweep.ts";

/**
 * Size the tag is drawn at when it is rendered at the canvas the pipeline
 * ships, chosen so the name's cap height lands at 24px in 1080x1920 — the
 * reference mark's. Orbitron caps are 0.72 em, so 24 / 0.72.
 *
 * It lived in AlcarazEdit while the edit drew this tag. The edit composites a
 * finished asset now and never sizes type, so the figure came back here, where
 * the only thing that still reads it is the standalone composition Root
 * renders for hand-editing in CapCut.
 */
export const CHANNEL_MARK_FONT_SIZE = 33.33;

/** Orbitron: sCapHeight 720 over unitsPerEm 1000. */
const CAP_RATIO = 0.72;

/* Everything below is a multiple of the name's cap height. */
/**
 * Bar geometry, measured off the reference mark rather than guessed.
 *
 * Its bar is 71px of core against a 42px two-line lockup — 1.69x what it
 * brackets. Width and gutter come straight across: a 9px bar and a 28px gap to
 * the first letter, against that mark's 24px cap.
 *
 * Height is 1.69x the lockup the bar brackets, not 1.69x the cap — the
 * reference's 71px bar stands against its 42px two-line lockup. Ours is
 * 11 + 6 + 24 = 41px, so 1.69 of that is ~69px, or 2.89 caps. It read as 1.7
 * for a while, which was the same ratio taken against a single line back when
 * this tag had no overline; restoring the overline made the bar merely span
 * what it brackets instead of framing it.
 */
const BAR_HEIGHT = 2.89;
const BAR_WIDTH = 0.375;
/**
 * Space held to the left of the first letter for the parked bar to sit in.
 *
 * The bar is centred on the slot boundary at the start of this gutter, so the
 * visible gap is BAR_GUTTER - BAR_WIDTH / 2. Sized to leave the reference's
 * 1.17 caps of air between bar and letter.
 */
const BAR_GUTTER = 1.36;

/**
 * The overline, measured off the reference in the 1080x1920 canvas.
 *
 * Its "MADE BY" caps are 11px against the handle's 24px, and 6px of air sits
 * between the two lines. Both are held as fractions of the handle's cap height
 * so the whole lockup still scales off one number.
 */
const OVERLINE_CAP = 11 / 24;
const OVERLINE_GAP = 6 / 24;
/** Tracking on the overline, in ems of its own size. */
const OVERLINE_TRACKING = 0.16;
/**
 * Slack the two line boxes bring with them, in handle cap heights.
 *
 * OVERLINE_GAP is a claim about caps, but what CSS stacks is line boxes: at
 * lineHeight 1 each box is a full em and the caps sit inside it with leading
 * above and below, so butting the boxes together already leaves more air than
 * the target. This is that leftover, measured on a rendered still at shipping
 * size rather than derived from the font's metrics, and the overline's margin
 * is the difference between the two. Both terms scale with the same cap height,
 * so one measurement holds at every size.
 *
 * It happens to come out at the target: stacked flush, the two line boxes leave
 * 6px between the bands at the shipping cap, so the margin resolves to zero.
 * Left as the difference of two named figures rather than collapsed to nothing,
 * because they are separate claims — one about the reference, one about the
 * font's leading — and the day either moves the margin stops being zero.
 */
const LINE_BOX_SLACK = 6 / 24;

/**
 * Legibility treatment.
 *
 * The hollow state is the whole risk in this design: an outlined glyph over a
 * sunlit hard court has almost no fill to carry it, so the dark contact edge
 * and the offset shadow are what keep it readable. The shadow is offset rather
 * than centred because a zero-offset blur floods the counters, and on hollow
 * type the counters are most of the letter.
 *
 * Both glyph states shadow themselves with `text-shadow`, which they could not
 * always do. While the solid state's fill was a `background-clip: text`
 * gradient it was not painted in its own colour at all, and CSS paints
 * backgrounds below text shadows, so a `text-shadow` there landed on top of
 * the ramp rather than behind the letter. Measured on a shipping-size still
 * that cost the fill two thirds of its brightness — peak luma 139 against the
 * 236 of the bar beside it — and `filter: drop-shadow`, which applies after
 * the element is composited, was the way out. A flat white fill has no
 * background to protect, so the trap left with the gradient and one mechanism
 * now serves both states.
 *
 * The edge and the solid shadow are expressed against cap height so neither
 * changes character with size, which is what went wrong with the fixed-pixel
 * version; the outline shadow's fixed pixels are already the values those
 * multiples resolve to at the 24px cap that ships.
 */
const contrastFor = (
  capHeight: number,
  overFootage: boolean,
): {
  edgeWidth: number;
  edgeColor: string;
  textShadow: string;
  solidShadow: string;
  overlineShadow: string;
} =>
  overFootage
    ? {
        edgeWidth: Math.max(1.1, capHeight * 0.055),
        edgeColor: "rgba(10,14,20,0.86)",
        textShadow:
          "0 2px 3px rgba(0,0,0,0.65), 0 4px 12px rgba(0,0,0,0.38)," +
          " 0 0 18px rgba(200,225,255,0.20)",
        solidShadow:
          `0 ${capHeight * 0.085}px ${capHeight * 0.125}px rgba(0,0,0,0.70),` +
          ` 0 ${capHeight * 0.17}px ${capHeight * 0.5}px rgba(0,0,0,0.42)`,
        overlineShadow:
          `0 ${capHeight * 0.085}px ${capHeight * 0.125}px rgba(0,0,0,0.75),` +
          ` 0 ${capHeight * 0.17}px ${capHeight * 0.5}px rgba(0,0,0,0.45)`,
      }
    : {
        edgeWidth: Math.max(0.8, capHeight * 0.035),
        edgeColor: "rgba(18,22,28,0.45)",
        textShadow:
          "0 1px 1px rgba(0,0,0,0.45), 0 3px 8px rgba(0,0,0,0.40)," +
          " 0 0 22px rgba(200,225,255,0.26)",
        solidShadow:
          `0 ${capHeight * 0.042}px ${capHeight * 0.042}px rgba(0,0,0,0.45),` +
          ` 0 ${capHeight * 0.125}px ${capHeight * 0.33}px rgba(0,0,0,0.40)`,
        overlineShadow:
          `0 ${capHeight * 0.042}px ${capHeight * 0.042}px rgba(0,0,0,0.50),` +
          ` 0 ${capHeight * 0.125}px ${capHeight * 0.33}px rgba(0,0,0,0.42)`,
      };

/**
 * The bar, as a zero-width flex item.
 *
 * Width zero and an absolutely positioned child mean it can be dropped between
 * any two letters without moving them, which is what lets it travel through
 * the word instead of shoving it along.
 */
const Bar: React.FC<{
  capHeight: number;
  opacity: number;
}> = ({ capHeight, opacity }) => {
  const width = capHeight * BAR_WIDTH;
  const height = capHeight * BAR_HEIGHT;
  return (
    <span
      // Zero width is what lets the bar sit between two letters without moving
      // them. Its vertical placement leans on the row's `alignItems: center`
      // just as hard: this span is empty and so zero-height, and centring that
      // box on the flex line is what makes `top: -height / 2` below resolve to
      // the line's middle. Switch the row back to `stretch` and the bar flies
      // off the top.
      style={{
        position: "relative",
        width: 0,
        flexShrink: 0,
      }}
    >
      <div
        // Flat white with a cool halo, where the fire ramp used to be. The
        // halo is what separates a 9px bar from bright footage; keeping it
        // cool rather than neutral stops the white reading as grey against a
        // blue hard court.
        style={{
          position: "absolute",
          left: -width / 2,
          top: -height / 2,
          width,
          height,
          borderRadius: width * 0.3,
          opacity,
          background: "#FFFFFF",
          boxShadow:
            "0 0 14px rgba(198,224,255,0.75), 0 2px 6px rgba(0,0,0,0.45)",
        }}
      />
    </span>
  );
};

/**
 * The "MADE BY" overline.
 *
 * Upright while the handle slants: the reference sets the two lines that way,
 * and a slanted 11px cap loses more to the shear than it gains in character.
 *
 * It takes the shadow half of the contrast treatment but not the contact edge.
 * The edge has a 1.1px floor so that it survives at all over footage, and at an
 * 11px cap that floor is a tenth of the cap — a stroke that wide is painted
 * over the fill from both sides and would close these letterforms up. Solid
 * white this small carries on the shadow alone.
 */
const MadeByLine: React.FC<{
  capHeight: number;
  opacity: number;
  overFootage: boolean;
}> = ({ capHeight, opacity, overFootage }) => {
  const cap = capHeight * OVERLINE_CAP;
  const fontSize = cap / CAP_RATIO;
  const tracking = fontSize * OVERLINE_TRACKING;
  return (
    <div
      style={{
        fontFamily: orbitron.fontFamily,
        fontWeight: 700,
        fontSize,
        lineHeight: 1,
        letterSpacing: tracking,
        // Tracking is applied after the last letter too, so the box runs one
        // whole space wider than the type it holds and centring the box would
        // sit the words half a space left of the handle's centre. Pulling that
        // trailing space back off the margin centres what is actually inked.
        marginRight: -tracking,
        marginBottom: capHeight * (OVERLINE_GAP - LINE_BOX_SLACK),
        whiteSpace: "pre",
        color: "#FFFFFF",
        textShadow: contrastFor(cap, overFootage).overlineShadow,
        opacity,
      }}
    >
      MADE BY
    </div>
  );
};

const NameLine: React.FC<{
  text: string;
  frame: number;
  capHeight: number;
  overFootage: boolean;
}> = ({ text, frame, capHeight, overFootage }) => {
  const letters = text.split("");
  const n = letters.length;
  const contrast = contrastFor(capHeight, overFootage);
  const barOpacity = barOpacityAt(frame);
  // Ceil, not round: slotAt reveals and fills a slot once the cursor is past
  // its left edge, so the count of live letters is ceil(cursor). Rounding put
  // the bar a whole letter behind that boundary on half the sweep-back frames
  // — a filled letter sitting to the right of the cursor that was supposedly
  // hollowing it out, with no opacity ramp there to disguise it.
  const slot = Math.ceil(cursorAt(frame, n));

  const glyphStyle = (fill: "solid" | "outline"): React.CSSProperties =>
    fill === "solid"
      ? {
          // No stroke on the solid state. A dark edge centred on the outline
          // eats 0.66px into a 24px cap from both sides, which at this size
          // reads as engraved rather than filled — the reference's typed
          // letters are clean white carrying a soft shadow, nothing more.
          // The hollow state below still needs it: an unedged white outline
          // over a sunlit court has nothing separating it from the court.
          color: "#FFFFFF",
          textShadow: contrast.solidShadow,
        }
      : {
          color: "transparent",
          WebkitTextStrokeWidth: contrast.edgeWidth,
          WebkitTextStrokeColor: "rgba(255,255,255,0.96)",
          textShadow: contrast.textShadow,
        };

  return (
    <div
      style={{
        display: "flex",
        alignItems: "center",
        fontFamily: orbitron.fontFamily,
        fontWeight: 800,
        fontStyle: "italic",
        fontSize: capHeight / CAP_RATIO,
        lineHeight: 1,
        whiteSpace: "pre",
      }}
    >
      {slot === 0 ? <Bar capHeight={capHeight} opacity={barOpacity} /> : null}
      <span
        style={{ width: capHeight * BAR_GUTTER, flexShrink: 0 }}
        aria-hidden
      />
      {letters.map((ch, i) => {
        const state = slotAt(i, n, frame);
        return (
          <React.Fragment key={i}>
            <span
              style={{
                display: "inline-block",
                opacity: state.opacity,
                ...(state.fill === "hidden"
                  ? { visibility: "hidden" as const }
                  : glyphStyle(state.fill)),
              }}
            >
              {ch}
            </span>
            {slot === i + 1 ? (
              <Bar capHeight={capHeight} opacity={barOpacity} />
            ) : null}
          </React.Fragment>
        );
      })}
    </div>
  );
};

export const AlcarazMadeBy: React.FC<{
  name?: string;
  /** Name size in px. The whole tag scales off this. */
  fontSize?: number;
  /**
   * Multiplier applied to the current frame before any timing is read. Every
   * constant in madeBySweep is expressed in 30fps frames, so a 60fps
   * composition passes 0.5 to play the tag at its designed speed.
   */
  frameScale?: number;
  /** Strengthen the dark edge and halo for legibility over video. */
  overFootage?: boolean;
}> = ({
  name = CHANNEL_HANDLE,
  fontSize = 96,
  frameScale = 1,
  overFootage = false,
}) => {
  const frame = useCurrentFrame() * frameScale;
  const capHeight = fontSize * CAP_RATIO;

  // No whole-tag fade. madeBySweep already brings the bar up from nothing and
  // clears every letter before the last rendered frame, so a fade on top of it
  // would double-dim the entry and smear the left-to-right wipe on the way out.
  // Timing lives in one place; this component only draws what it is told.
  return (
    <AbsoluteFill style={{ justifyContent: "center", alignItems: "center" }}>
      {/* The overline is centred on the handle row's box, which runs from the
          parked bar to the last letter — the same span the reference centres
          its own overline over. The bar is a zero-width item, so the box does
          not change width as it travels and the overline cannot drift. */}
      <div
        style={{
          display: "flex",
          flexDirection: "column",
          alignItems: "center",
        }}
      >
        <MadeByLine
          capHeight={capHeight}
          opacity={madeByOpacityAt(frame)}
          overFootage={overFootage}
        />
        <NameLine
          text={name}
          frame={frame}
          capHeight={capHeight}
          overFootage={overFootage}
        />
      </div>
    </AbsoluteFill>
  );
};

export default AlcarazMadeBy;
