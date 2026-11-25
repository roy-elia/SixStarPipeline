/**
 * AlcarazSubscribe — the ask.
 *
 * The edit already carried a sign-off, so viewers knew whose video it was and
 * were never invited to follow it: 8 subscribers from 27,571 views. This is
 * deliberately a different object from the sign-off. The tag states authorship
 * and belongs to the brand; this one wants a tap, so it reads as a control —
 * a filled pill with a play glyph — rather than as more typography.
 *
 * It rides the ending the edit already has. It never extends the composition.
 */

import React from "react";
import { interpolate, useCurrentFrame } from "remotion";
import { loadFont as loadSaira } from "@remotion/google-fonts/Saira";
import { loadFont as loadInter } from "@remotion/google-fonts/Inter";

const saira = loadSaira("italic", { weights: ["900"] });
const inter = loadInter("normal", { weights: ["600"] });

/** YouTube's own affordance colour; the gesture is instantly legible. */
const SUBSCRIBE_RED = "#FF0033";

export type AlcarazSubscribeProps = {
  /** Distance from the top of the canvas, measured off the letterbox bar. */
  topOffset: number;
  /** Height of the band the cue is laid out inside. */
  height: number;
  /** Frames the cue is mounted for, used to time its own entrance and exit. */
  durationInFrames: number;
  /** Channel handle shown beside the ask; empty shows the pill alone. */
  handle?: string;
  fontSize?: number;
};

export const AlcarazSubscribe: React.FC<AlcarazSubscribeProps> = ({
  topOffset,
  height,
  durationInFrames,
  handle = "",
  fontSize = 34,
}) => {
  const frame = useCurrentFrame();

  // Rise and settle, then leave the same way. A cue that pops loses the eye at
  // the moment the point is landing; the whole value of this placement is that
  // it does not compete with the tennis.
  const enter = interpolate(frame, [0, 8], [0, 1], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });
  const exit = interpolate(
    frame,
    [Math.max(0, durationInFrames - 8), durationInFrames],
    [1, 0],
    { extrapolateLeft: "clamp", extrapolateRight: "clamp" },
  );
  const presence = Math.min(enter, exit);
  const lift = interpolate(presence, [0, 1], [14, 0]);

  const padY = fontSize * 0.42;
  const padX = fontSize * 0.72;

  return (
    <div
      style={{
        position: "absolute",
        top: topOffset,
        left: 0,
        right: 0,
        height,
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        gap: fontSize * 0.5,
        opacity: presence,
        transform: `translateY(${lift}px)`,
        pointerEvents: "none",
      }}
    >
      <div
        style={{
          display: "flex",
          alignItems: "center",
          gap: fontSize * 0.42,
          background: SUBSCRIBE_RED,
          borderRadius: 999,
          padding: `${padY}px ${padX}px`,
          // The pill sits on footage, so it carries its own separation rather
          // than relying on whatever is behind it.
          boxShadow: "0 2px 10px rgba(0,0,0,.45)",
        }}
      >
        <svg
          width={fontSize * 0.82}
          height={fontSize * 0.82}
          viewBox="0 0 24 24"
          aria-hidden="true"
        >
          <path d="M8 5.5v13l11-6.5-11-6.5z" fill="#FFFFFF" />
        </svg>
        <span
          style={{
            fontFamily: saira.fontFamily,
            fontWeight: 900,
            fontStyle: "italic",
            fontSize,
            lineHeight: 1,
            color: "#FFFFFF",
            letterSpacing: fontSize * 0.01,
          }}
        >
          SUBSCRIBE
        </span>
      </div>
      {handle ? (
        <span
          style={{
            fontFamily: inter.fontFamily,
            fontWeight: 600,
            fontSize: fontSize * 0.74,
            lineHeight: 1,
            color: "#FFFFFF",
            textShadow: "0 1px 6px rgba(0,0,0,.7), 0 0 2px rgba(0,0,0,.9)",
          }}
        >
          {handle}
        </span>
      ) : null}
    </div>
  );
};
