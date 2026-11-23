import React from "react";
import {
  AbsoluteFill,
  interpolate,
  useCurrentFrame,
  useVideoConfig,
} from "remotion";

/**
 * DevTestSource — a dev-only stand-in for a scraped source video.
 *
 * Renders a labeled, animated 720p clip whose big on-screen counter shows the
 * current source second. Render it to `public/sample.mp4` and it becomes a
 * fixture for exercising AlcarazEdit locally (the counter makes it obvious that
 * each trimmed segment pulls the correct source timestamp). Not used by the
 * pipeline itself.
 */

export const DEV_SOURCE_FPS = 30;
export const DEV_SOURCE_SECONDS = 31;
export const DEV_SOURCE_DURATION = DEV_SOURCE_FPS * DEV_SOURCE_SECONDS;

export const DevTestSource: React.FC = () => {
  const frame = useCurrentFrame();
  const { fps, width, height } = useVideoConfig();
  const seconds = frame / fps;
  const hue = interpolate(frame % 300, [0, 300], [0, 360]);
  const dotX = interpolate(frame % 120, [0, 120], [0.1, 0.9]) * width;

  return (
    <AbsoluteFill
      style={{
        background: `linear-gradient(135deg, hsl(${hue}, 65%, 22%), hsl(${(hue + 120) % 360}, 60%, 38%))`,
        justifyContent: "center",
        alignItems: "center",
        fontFamily: "sans-serif",
        color: "#FFFFFF",
      }}
    >
      <div style={{ fontSize: 260, fontWeight: 800, lineHeight: 1 }}>
        {seconds.toFixed(1)}s
      </div>
      <div style={{ fontSize: 64, opacity: 0.85, marginTop: 12 }}>
        frame {frame}
      </div>
      <div
        style={{
          position: "absolute",
          top: height * 0.12,
          left: dotX - 40,
          width: 80,
          height: 80,
          borderRadius: "50%",
          background: "#FFD400",
          boxShadow: "0 0 40px rgba(255,212,0,0.8)",
        }}
      />
    </AbsoluteFill>
  );
};

export default DevTestSource;
