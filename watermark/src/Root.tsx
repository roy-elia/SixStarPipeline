import "./index.css";
import React from "react";
import { AbsoluteFill, Composition, CalculateMetadataFunction } from "remotion";
import {
  AlcarazAttackCinematic,
  CINEMATIC_DURATION,
} from "./AlcarazAttackCinematic";
import { AlcarazAttackTextMark } from "./AlcarazAttackTextMark";
import {
  AlcarazMadeBy,
  CHANNEL_MARK_FONT_SIZE,
  MADEBY_DURATION,
} from "./AlcarazMadeBy";
import {
  AlcarazEdit,
  ALCARAZ_EDIT_FPS,
  ALCARAZ_EDIT_HEIGHT,
  ALCARAZ_EDIT_WIDTH,
  calculateAlcarazEditMetadata,
  DEFAULT_ALCARAZ_EDIT_PROPS,
} from "./AlcarazEdit";
import {
  DevTestSource,
  DEV_SOURCE_DURATION,
  DEV_SOURCE_FPS,
} from "./DevTestSource";
import {
  calculateOriginalAnalysisMetadata,
  DEFAULT_ORIGINAL_ANALYSIS_PROPS,
  OriginalAnalysis,
  ORIGINAL_ANALYSIS_FPS,
  ORIGINAL_ANALYSIS_HEIGHT,
  ORIGINAL_ANALYSIS_WIDTH,
} from "./OriginalAnalysis";

/** Still PNGs export with a transparent PNG image format. */
const stillTransparentMetadata: CalculateMetadataFunction<
  Record<string, unknown>
> = async () => {
  return { defaultVideoImageFormat: "png" };
};

/** Preview the white text mark over dark mock footage to judge legibility. */
const TextMarkPreview: React.FC<{ placement: "corner" | "tile" }> = ({
  placement,
}) => {
  return (
    <AbsoluteFill
      style={{
        background:
          "linear-gradient(120deg, #0A0F16 0%, #243447 45%, #C9D4DE 100%)",
      }}
    >
      <AlcarazAttackTextMark placement={placement} />
    </AbsoluteFill>
  );
};

/** Default export settings: transparent ProRes 4444. */
const transparentMetadata: CalculateMetadataFunction<
  Record<string, unknown>
> = async () => {
  return {
    defaultCodec: "prores",
    defaultVideoImageFormat: "png",
    defaultPixelFormat: "yuva444p10le",
    defaultProResProfile: "4444",
  };
};

/**
 * Wraps the transparent watermark on a solid background, for editors that
 * can't keep video transparency (CapCut, iMovie):
 *   - black background -> "Screen" blend mode (preserves glow + fades)
 *   - green background -> Chroma key / "Green Screen"
 */
const OnSolid: React.FC<{ background: string }> = ({ background }) => {
  return (
    <AbsoluteFill style={{ backgroundColor: background }}>
      <AlcarazAttackCinematic />
    </AbsoluteFill>
  );
};

const MadeByOnSolid: React.FC<{ background: string }> = ({ background }) => {
  return (
    <AbsoluteFill style={{ backgroundColor: background }}>
      <AlcarazMadeBy />
    </AbsoluteFill>
  );
};

/** Preview the sign-off tag over mixed light/dark mock footage. */
const MadeByPreview: React.FC = () => {
  return (
    <AbsoluteFill
      style={{
        background:
          "linear-gradient(115deg, #1A2430 0%, #44525F 42%, #AEB6BE 70%, #E4E8EC 100%)",
      }}
    >
      <AlcarazMadeBy />
    </AbsoluteFill>
  );
};

/** Dark mock-footage background, only for previewing how the overlay reads. */
const PreviewDark: React.FC = () => {
  return (
    <AbsoluteFill
      style={{
        background:
          "radial-gradient(120% 90% at 50% 30%, #2C3A4A 0%, #16202B 55%, #0A0F16 100%)",
      }}
    >
      <AlcarazAttackCinematic />
    </AbsoluteFill>
  );
};

export const RemotionRoot: React.FC = () => {
  return (
    <>
      {/* The pipeline's final edit: source supercut + overlays, no channel watermark */}
      <Composition
        id="AlcarazEdit"
        component={AlcarazEdit}
        durationInFrames={1}
        fps={ALCARAZ_EDIT_FPS}
        width={ALCARAZ_EDIT_WIDTH}
        height={ALCARAZ_EDIT_HEIGHT}
        defaultProps={DEFAULT_ALCARAZ_EDIT_PROPS}
        calculateMetadata={calculateAlcarazEditMetadata}
      />
      <Composition
        id="OriginalAnalysis"
        component={OriginalAnalysis}
        durationInFrames={60 * ORIGINAL_ANALYSIS_FPS}
        fps={ORIGINAL_ANALYSIS_FPS}
        width={ORIGINAL_ANALYSIS_WIDTH}
        height={ORIGINAL_ANALYSIS_HEIGHT}
        defaultProps={DEFAULT_ORIGINAL_ANALYSIS_PROPS}
        calculateMetadata={calculateOriginalAnalysisMetadata}
      />

      {/* Transparent master (ProRes 4444 / WebM alpha) */}
      <Composition
        id="AlcarazAttackCinematic"
        component={AlcarazAttackCinematic}
        durationInFrames={CINEMATIC_DURATION}
        fps={30}
        width={1920}
        height={1080}
        calculateMetadata={transparentMetadata}
      />
      {/* Opaque MP4 on black — use with the "Screen" blend mode (CapCut etc.) */}
      <Composition
        id="AlcarazAttackCinematic-Black"
        component={OnSolid}
        durationInFrames={CINEMATIC_DURATION}
        fps={30}
        width={1920}
        height={1080}
        defaultProps={{ background: "#000000" }}
      />
      {/* Opaque MP4 on green — use with Chroma key / Green Screen (iMovie etc.) */}
      <Composition
        id="AlcarazAttackCinematic-Green"
        component={OnSolid}
        durationInFrames={CINEMATIC_DURATION}
        fps={30}
        width={1920}
        height={1080}
        defaultProps={{ background: "#00B140" }}
      />
      {/* Dev-only: overlay on dark mock footage to judge how it reads */}
      <Composition
        id="Preview"
        component={PreviewDark}
        durationInFrames={CINEMATIC_DURATION}
        fps={30}
        width={1920}
        height={1080}
      />

      {/* ---- Minimalist text watermark (still PNGs, transparent) ---- */}

      {/* Full-frame 1920x1080 with the handle in the bottom-right corner —
          drop on a track above your clip, stretch to length, done. */}
      <Composition
        id="TextMark-Corner"
        component={AlcarazAttackTextMark}
        durationInFrames={1}
        fps={30}
        width={1920}
        height={1080}
        defaultProps={{ placement: "corner" as const }}
        calculateMetadata={stillTransparentMetadata}
      />
      {/* Tight standalone asset — centered handle on a small transparent
          canvas, for placing/scaling anywhere. */}
      <Composition
        id="TextMark-Tile"
        component={AlcarazAttackTextMark}
        durationInFrames={1}
        fps={30}
        width={1100}
        height={260}
        defaultProps={{ placement: "tile" as const }}
        calculateMetadata={stillTransparentMetadata}
      />

      {/* Dev-only previews over mock footage to judge white-on-bright legibility */}
      <Composition
        id="TextMark-Preview-Corner"
        component={TextMarkPreview}
        durationInFrames={1}
        fps={30}
        width={1920}
        height={1080}
        defaultProps={{ placement: "corner" as const }}
      />
      <Composition
        id="TextMark-Preview-Tile"
        component={TextMarkPreview}
        durationInFrames={1}
        fps={30}
        width={1920}
        height={1080}
        defaultProps={{ placement: "tile" as const }}
      />

      {/* ---- "@ALCARAZATTACK" sign-off tag ----
          Orbitron, slanted, white throughout. A bar types the handle in,
          sweeps back hollowing each letter to a white outline and bringing a
          "MADE BY" overline up with it, holds, then clears. No chrome fill and
          no scramble — those belonged to the tag this replaced. */}

      {/* Transparent master (ProRes 4444 / WebM alpha) */}
      <Composition
        id="AlcarazMadeBy"
        component={AlcarazMadeBy}
        durationInFrames={MADEBY_DURATION}
        fps={30}
        width={1920}
        height={1080}
        calculateMetadata={transparentMetadata}
      />
      {/* Opaque MP4 on black — use with the "Screen" blend mode (CapCut etc.) */}
      <Composition
        id="AlcarazMadeBy-Black"
        component={MadeByOnSolid}
        durationInFrames={MADEBY_DURATION}
        fps={30}
        width={1920}
        height={1080}
        defaultProps={{ background: "#000000" }}
      />
      {/* Opaque MP4 on green — use with Chroma key / Green Screen (iMovie etc.) */}
      <Composition
        id="AlcarazMadeBy-Green"
        component={MadeByOnSolid}
        durationInFrames={MADEBY_DURATION}
        fps={30}
        width={1920}
        height={1080}
        defaultProps={{ background: "#00B140" }}
      />
      {/* Dev-only: judge how the hollow white outline reads over mixed footage */}
      <Composition
        id="AlcarazMadeBy-Preview"
        component={MadeByPreview}
        durationInFrames={MADEBY_DURATION}
        fps={30}
        width={1920}
        height={1080}
      />
      {/* Dev-only: the tag at the exact size and canvas the pipeline ships,
          so its lockup can be measured rather than assumed. */}
      <Composition
        id="AlcarazMadeBy-AtPipelineSize"
        component={AlcarazMadeBy}
        durationInFrames={MADEBY_DURATION}
        fps={30}
        width={1080}
        height={1920}
        defaultProps={{ fontSize: CHANNEL_MARK_FONT_SIZE, overFootage: true }}
      />

      {/* Dev-only: render this to public/sample.mp4 as a labeled stand-in source */}
      <Composition
        id="DevTestSource"
        component={DevTestSource}
        durationInFrames={DEV_SOURCE_DURATION}
        fps={DEV_SOURCE_FPS}
        width={1280}
        height={720}
      />
    </>
  );
};
