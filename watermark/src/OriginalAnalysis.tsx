import {Audio} from "@remotion/media";
import React from "react";
import {
  AbsoluteFill,
  CalculateMetadataFunction,
  Easing,
  Img,
  interpolate,
  Series,
  staticFile,
  useCurrentFrame,
  useVideoConfig,
} from "remotion";

import {FIRE_TEXT_GRADIENT, GOLD, PALE} from "./brandPalette";
import {originalAnalysisDurationInFrames} from "./originalAnalysisTiming";

export {ORIGINAL_ANALYSIS_FPS} from "./originalAnalysisTiming";
export const ORIGINAL_ANALYSIS_WIDTH = 1080;
export const ORIGINAL_ANALYSIS_HEIGHT = 1920;

export type OriginalAnalysisSegment = {
  role: "hook" | "context" | "evidence" | "conclusion";
  durationSeconds: number;
  heading: string;
  narration: string;
  visualSrc: string | null;
};

export type OriginalAnalysisProps = {
  title: string;
  series: string;
  durationSeconds: number;
  voiceSrc: string;
  segments: OriginalAnalysisSegment[];
};

export const DEFAULT_ORIGINAL_ANALYSIS_PROPS: OriginalAnalysisProps = {
  title: "The point pattern that changes the rally",
  series: "Alcaraz Attack — Original Analysis",
  durationSeconds: 60,
  voiceSrc: "voice.wav",
  segments: [
    {role: "hook", durationSeconds: 2, heading: "The claim", narration: "One clear claim.", visualSrc: null},
    {role: "context", durationSeconds: 18, heading: "Context", narration: "Set the match context.", visualSrc: null},
    {role: "evidence", durationSeconds: 28, heading: "Evidence", narration: "Show the original diagram and evidence.", visualSrc: null},
    {role: "conclusion", durationSeconds: 12, heading: "Takeaway", narration: "State one grounded takeaway.", visualSrc: null},
  ],
};

export const calculateOriginalAnalysisMetadata: CalculateMetadataFunction<
  OriginalAnalysisProps
> = async ({props}) => ({
  durationInFrames: originalAnalysisDurationInFrames(props.durationSeconds),
});

const Segment: React.FC<{segment: OriginalAnalysisSegment; index: number; series: string; title: string}> = ({
  segment,
  index,
  series,
  title,
}) => {
  const frame = useCurrentFrame();
  const {fps} = useVideoConfig();
  const enter = interpolate(frame, [0, 0.45 * fps], [0, 1], {
    easing: Easing.bezier(0.16, 1, 0.3, 1),
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });
  const diagramProgress = interpolate(
    frame,
    [0, Math.max(1, segment.durationSeconds * fps - 1)],
    [0, 1],
    {extrapolateLeft: "clamp", extrapolateRight: "clamp"},
  );
  return (
    <AbsoluteFill style={{backgroundColor: "#07111f", color: "white", fontFamily: "Arial, Helvetica, sans-serif"}}>
      <div style={{position: "absolute", inset: 0, background: `radial-gradient(circle at ${20 + diagramProgress * 60}% 28%, #173451 0%, #07111f 54%, #02070d 100%)`}} />
      <div style={{position: "absolute", top: 86, left: 70, right: 70, display: "flex", justifyContent: "space-between", fontSize: 28, letterSpacing: 3, color: PALE}}>
        <span>{series.toUpperCase()}</span><span>{String(index + 1).padStart(2, "0")} / 04</span>
      </div>
      <div style={{position: "absolute", top: 190, left: 70, right: 70, opacity: enter, transform: `translateY(${(1 - enter) * 28}px)`}}>
        <div style={{fontSize: 24, color: "rgba(255,255,255,.72)", marginBottom: 18}}>{title}</div>
        <div style={{fontSize: 34, textTransform: "uppercase", letterSpacing: 5, color: GOLD}}>{segment.heading}</div>
      </div>
      <div style={{position: "absolute", top: 315, left: 70, right: 70, height: 760, borderRadius: 34, overflow: "hidden", border: "2px solid rgba(255,217,120,.35)", backgroundColor: "rgba(3,12,22,.72)"}}>
        {segment.visualSrc ? (
          <Img src={staticFile(segment.visualSrc)} style={{width: "100%", height: "100%", objectFit: "contain"}} />
        ) : (
          <AbsoluteFill style={{alignItems: "center", justifyContent: "center"}}>
            <div style={{width: 700, height: 360, border: `5px solid ${GOLD}`, borderRadius: 180, transform: `rotate(${diagramProgress * 8 - 4}deg)`, opacity: 0.78}} />
            <div style={{position: "absolute", width: 22, height: 22, borderRadius: 11, backgroundColor: PALE, left: 180 + diagramProgress * 620, top: 500 - Math.sin(diagramProgress * Math.PI) * 260}} />
          </AbsoluteFill>
        )}
      </div>
      <div style={{position: "absolute", left: 70, right: 70, bottom: 180, fontSize: segment.role === "hook" ? 76 : 58, lineHeight: 1.12, fontWeight: 800, opacity: enter, backgroundImage: segment.role === "hook" ? FIRE_TEXT_GRADIENT : undefined, backgroundClip: segment.role === "hook" ? "text" : undefined, color: segment.role === "hook" ? "transparent" : "white"}}>
        {segment.narration}
      </div>
      <div style={{position: "absolute", left: 70, right: 70, bottom: 110, height: 6, backgroundColor: "rgba(255,255,255,.15)"}}>
        <div style={{height: "100%", width: `${diagramProgress * 100}%`, backgroundColor: GOLD}} />
      </div>
    </AbsoluteFill>
  );
};

export const OriginalAnalysis: React.FC<OriginalAnalysisProps> = ({
  title,
  series,
  voiceSrc,
  segments,
}) => {
  const {fps} = useVideoConfig();
  return (
    <AbsoluteFill>
      <Audio src={staticFile(voiceSrc)} />
      <Series>
        {segments.map((segment, index) => (
          <Series.Sequence
            key={`${segment.role}-${index}`}
            durationInFrames={Math.round(segment.durationSeconds * fps)}
            premountFor={fps}
          >
            <Segment segment={segment} index={index} series={series} title={title} />
          </Series.Sequence>
        ))}
      </Series>
    </AbsoluteFill>
  );
};
