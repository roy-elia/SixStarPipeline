import React from "react";
import { AbsoluteFill } from "remotion";
import { loadFont } from "@remotion/google-fonts/Montserrat";

/**
 * AlcarazAttackTextMark — minimalist, text-only transparent watermark for the
 * YouTube channel @alcarazattack. Just the handle in clean white Montserrat,
 * no background, no icon. A faint soft shadow is baked in so pure-white type
 * stays legible over bright footage (it never reads as a box).
 *
 * Two placements share this component:
 *   - "corner": positioned bottom-right on a full 1920x1080 frame -> drop on a
 *     track above your clip and you're done.
 *   - "tile":   centered on a tight canvas -> a standalone asset you can scale
 *     and place anywhere.
 */

const { fontFamily } = loadFont("normal", { weights: ["600"] });

export type TextMarkPlacement = "corner" | "tile";

const WHITE = "#FFFFFF";

/** Soft shadow for cross-background legibility, no visible box. */
const SHADOW = [
  "0 1px 2px rgba(0,0,0,0.40)",
  "0 2px 10px rgba(0,0,0,0.28)",
  "0 0 1px rgba(0,0,0,0.35)",
].join(", ");

const Handle: React.FC<{ fontSize: number }> = ({ fontSize }) => {
  return (
    <div
      style={{
        fontFamily,
        fontWeight: 600,
        fontSize,
        letterSpacing: fontSize * 0.012,
        color: WHITE,
        textShadow: SHADOW,
        whiteSpace: "pre",
        lineHeight: 1,
        // ~90% keeps it refined rather than a harsh 100% white; raise/lower
        // freely in your editor.
        opacity: 0.92,
      }}
    >
      {/* the "@" sits slightly back so the name reads first */}
      <span style={{ opacity: 0.62 }}>@</span>
      <span>alcarazattack</span>
    </div>
  );
};

export const AlcarazAttackTextMark: React.FC<{
  placement?: TextMarkPlacement;
  /** override the font size (px) if you want it bigger/smaller */
  fontSize?: number;
}> = ({ placement = "tile", fontSize }) => {
  if (placement === "corner") {
    return (
      <AbsoluteFill
        style={{
          justifyContent: "flex-end",
          alignItems: "flex-end",
          padding: "0 64px 56px 0",
        }}
      >
        <Handle fontSize={fontSize ?? 40} />
      </AbsoluteFill>
    );
  }

  return (
    <AbsoluteFill style={{ justifyContent: "center", alignItems: "center" }}>
      <Handle fontSize={fontSize ?? 84} />
    </AbsoluteFill>
  );
};

export default AlcarazAttackTextMark;
