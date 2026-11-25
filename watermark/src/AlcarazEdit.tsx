import React from "react";
import {
  AbsoluteFill,
  CalculateMetadataFunction,
  interpolate,
  OffthreadVideo,
  Sequence,
  Series,
  staticFile,
  useCurrentFrame,
} from "remotion";

import { PLATE } from "./brandPalette";
import { AlcarazSubscribe } from "./AlcarazSubscribe";
import {
  channelMarkFrames,
  channelMarkFrameScale,
  channelMarkStartFrame,
  channelMarkTopOffset,
  planSegments,
  totalDurationInFrames,
} from "./editTiming";
import type { AlcarazEditClip, ChannelMarkAnchor } from "./editTiming";
import { subscribeCueFrames, subscribeCueStartFrame } from "./subscribeCue";
import { analysisCalloutStartFrame } from "./analysisTiming";
import { coverPlacement, coverWindowInFrames } from "./channelMarkCover";
import { markPlacement } from "./channelMarkAsset";
import markSrc from "../assets/channel-mark.webm";
import type { ChannelMarkCover } from "./channelMarkCover";

/** Band the subscribe cue lays out inside, matched to the sign-off's. */
const SUBSCRIBE_CUE_HEIGHT = 76;

/**
 * AlcarazEdit — the pipeline's real renderer.
 *
 * The Creative Strategist produces source-relative clip ranges totaling
 * 20-45 seconds. Normal plans still prefer 30-45 seconds; the lower tier rescues
 * a complete native point when the rights-cleared source has no more footage.
 * This composition uses contain framing so horizontal footage stays readable with black bars,
 * and it signs off with the channel mark - against the letterbox bar normally,
 * or over a removed source mark when the renderer sends a cover.
 *
 * Everything is deterministic; the output is a vertical 1080x1920 MP4.
 */

/* ---------------------------------------------------------------- config */
// 60 was tried and reverted on 2026-08-17. The argument for it stands on the
// picture: the sources are 60 fps and the subject is fast enough that halving
// the frame rate is the most visible loss in the whole chain. It lost on the
// machine. Doubling the frames took the median successful render from 3.3 to
// 23.0 minutes against a 1200s timeout, so the median render no longer fit
// inside its own budget and the failure rate went 23% to 53% - and a failed
// render discards a candidate that already cost discovery, the quality gates,
// rights, vision and the strategist. Half the output was buying smoothness on
// the half that survived.
//
// Raise this again when renders are not the constraint - a quieter box, or the
// upscale rescue off - and not before. Every overlay timing below derives from
// this constant, so changing it retimes the composition intact; a 60 fps source
// simply drops to every other frame. `_RENDER_FPS` in services/renderer.py must
// change with it, and tests/test_render_fps_coupling.py enforces that.
export const ALCARAZ_EDIT_FPS = 30;
export const ALCARAZ_EDIT_WIDTH = 1080;
export const ALCARAZ_EDIT_HEIGHT = 1920;

/**
 * The sign-off's geometry on this canvas, resolved once.
 *
 * Derived from the asset rather than measured off a render, which is what the
 * drawn tag needed: the asset's band is a fixed fraction of its own canvas, so
 * scaling it is arithmetic. channelMarkAsset holds the fractions and why they
 * are what they are.
 */
const MARK = markPlacement(ALCARAZ_EDIT_WIDTH);
/**
 * Height of the box the mark is centred in.
 *
 * It matters because channelMarkTopOffset subtracts this from the canvas to
 * place the box, and the mark centres inside it: too tall a box and the mark
 * floats away from the picture edge by half the slack. At 96px it is 20px
 * taller than the drawn tag it replaces, because the asset carries a glow the
 * drawn one did not.
 */
const CHANNEL_MARK_HEIGHT = MARK.bandHeight;

const CONTEXT_SECONDS = 1.25;
const REPLAY_LABEL_SECONDS = 0.9;
const CLIP_OVERLAY_SECONDS = 1.5;
const ANALYSIS_CALLOUT_SECONDS = 2.2;
const MIN_SAFE_LETTERBOX_HEIGHT = 140;
const PREMOUNT_FRAMES = 15;
const TEXT_FONT = "Arial, Helvetica, sans-serif";

/* ----------------------------------------------------------------- props */
export type { AlcarazEditClip };

export type AlcarazEditProps = {
  /** Basename resolved via staticFile(), or an http(s) URL (Studio preview). */
  sourceSrc: string;
  /** Probed display dimensions used to size the source without distortion. */
  sourceWidth: number | null;
  sourceHeight: number | null;
  clips: AlcarazEditClip[];
  hookText: string;
  contextText: string;
  /** Grounded mid-edit observation for the analysis experiment variant. */
  analysisText: string;
  muteSource: boolean;
  /** Whether the channel sign-off may be composited. */
  showChannelBranding: boolean;
  /**
   * Whether the subscribe cue may be composited. Separate from the sign-off
   * because the cue names no channel, so a channel whose sign-off asset is not
   * ready yet can still ask for the subscription.
   */
  showSubscribeCue: boolean;
  /** Channel handle printed beside the subscribe pill; empty prints none. */
  channelHandle: string;
  /**
   * Output frame the sign-off tag appears on, chosen upstream as the calmest
   * stretch of the edit. Clamped so the tag always finishes; 0 means "as early
   * as possible" and is what a caller that has not measured anything gets.
   */
  markStartInFrames: number;
  /**
   * Which edge of the picture the tag sits on, chosen upstream by measuring
   * which band is quieter during the moment it appears. Sources carry burned-in
   * captions and scorebugs in different places, so a fixed corner lands on top
   * of them on some videos and not others.
   */
  markAnchor: ChannelMarkAnchor;
  /**
   * The rectangle a source mark was removed from, in this composition's own
   * 1080x1920 space, or null when nothing was removed. When set, the tag takes
   * that place instead of the letterbox bar, and `opaque` asks for a plate
   * beneath it because the repair underneath was not clean.
   */
  channelMarkCover: ChannelMarkCover | null;
};

export const DEFAULT_ALCARAZ_EDIT_PROPS: AlcarazEditProps = {
  sourceSrc: "sample.mp4",
  sourceWidth: 1920,
  sourceHeight: 1080,
  hookText: "",
  contextText: "",
  analysisText: "",
  muteSource: false,
  showChannelBranding: true,
  showSubscribeCue: true,
  channelHandle: "@S6xStar",
  markStartInFrames: 0,
  markAnchor: "bottom",
  channelMarkCover: null,
  clips: [
    {
      startInSeconds: 0,
      endInSeconds: 30,
      overlayText: null,
      role: "primary",
      playbackRate: 1,
    },
  ],
};

export const fitSourceInsideCanvas = (
  sourceWidth: number | null,
  sourceHeight: number | null,
): {width: number; height: number} => {
  if (
    sourceWidth === null ||
    sourceHeight === null ||
    !Number.isFinite(sourceWidth) ||
    !Number.isFinite(sourceHeight) ||
    sourceWidth <= 0 ||
    sourceHeight <= 0
  ) {
    return {width: ALCARAZ_EDIT_WIDTH, height: ALCARAZ_EDIT_HEIGHT};
  }
  const scale = Math.min(
    ALCARAZ_EDIT_WIDTH / sourceWidth,
    ALCARAZ_EDIT_HEIGHT / sourceHeight,
  );
  return {
    width: Math.max(2, Math.floor((sourceWidth * scale) / 2) * 2),
    height: Math.max(2, Math.floor((sourceHeight * scale) / 2) * 2),
  };
};

/**
 * The animated sign-off, sitting at the bottom of the picture.
 *
 * Anchored off the measured letterbox bar rather than a fixed y, so it never
 * lands on the black on a source with a different aspect ratio. No scrim: the
 * asset carries its own glow and outline, which is what holds it over a sunlit
 * hard court, and a wash behind it reads as a smudge on the picture.
 *
 * Two boxes, because the asset is mostly empty. The outer one is the band —
 * the strip the mark actually occupies — and it is what the layout above
 * positions. The inner video is pulled up and left out of that box so its own
 * band lands inside it, and the transparent remainder of the 9:16 canvas hangs
 * out of all four sides. Nothing clips it: the overhang is transparent, and
 * clipping to the band would cut the glow at the one edge where it still
 * shows.
 *
 * `transparent` is what makes the alpha survive. Without it the mark composites
 * on black and the sign-off arrives as a filled rectangle.
 */
const ChannelMark: React.FC<{ topOffset: number; playbackRate: number }> = ({
  topOffset,
  playbackRate,
}) => (
  <AbsoluteFill>
    <div
      style={{
        position: "absolute",
        top: topOffset,
        left: 0,
        right: 0,
        height: CHANNEL_MARK_HEIGHT,
      }}
    >
      {/* The asset's whole canvas, hung off the box above by its own band.
          `left: 50%` puts this box's left edge on the centre line and the
          margins walk it back — left by everything ahead of the band, up by
          everything above it — so what lands centred on the box is the mark
          rather than 1215x2160 of mostly nothing.

          The video is sized at 100% of this box rather than in pixels of its
          own. Sizing it directly does not work: measured on a render, the
          frame comes out at the width of whatever encloses it no matter what
          `width` says, so a pixel size on the video silently became the band's
          width and drew the mark at 0.63 of the size it should have been. A
          box that is already the right size cannot be got wrong that way. */}
      <div
        style={{
          position: "absolute",
          left: "50%",
          top: 0,
          width: MARK.clipWidth,
          height: MARK.clipHeight,
          marginLeft: MARK.clipLeft - MARK.bandWidth / 2,
          marginTop: MARK.clipTop,
        }}
      >
        <OffthreadVideo
          src={markSrc}
          transparent
          muted
          playbackRate={playbackRate}
          style={{ width: "100%", height: "100%" }}
        />
      </div>
    </div>
  </AbsoluteFill>
);

export const calculateAlcarazEditMetadata: CalculateMetadataFunction<
  AlcarazEditProps
> = ({ props }) => {
  const segments = planSegments(props.clips, ALCARAZ_EDIT_FPS);
  return {
    durationInFrames: Math.max(1, totalDurationInFrames(segments)),
    fps: ALCARAZ_EDIT_FPS,
    width: ALCARAZ_EDIT_WIDTH,
    height: ALCARAZ_EDIT_HEIGHT,
  };
};

/* --------------------------------------------------------------- overlays */
const textOpacity = (frame: number, durationInFrames: number): number => {
  if (durationInFrames <= 2) {
    return 1;
  }
  const last = durationInFrames - 1;
  const fade = Math.max(1, Math.min(5, Math.floor((durationInFrames - 1) / 2)));
  const fadeInEnd = fade;
  const fadeOutStart = last - fade;
  if (fadeOutStart <= fadeInEnd) {
    const mid = Math.max(1, Math.floor(last / 2));
    return interpolate(frame, [0, mid, last], [0, 1, 0], {
      extrapolateLeft: "clamp", extrapolateRight: "clamp",
    });
  }
  return interpolate(frame, [0, fadeInEnd, fadeOutStart, last], [0, 1, 1, 0], {
    extrapolateLeft: "clamp", extrapolateRight: "clamp",
  });
};

const ClipOverlay: React.FC<{
  text: string;
  durationInFrames: number;
}> = ({ text, durationInFrames }) => {
  const frame = useCurrentFrame();
  return (
    <AbsoluteFill
      style={{
        justifyContent: "flex-end",
        alignItems: "center",
        paddingBottom: 72,
        opacity: textOpacity(frame, durationInFrames),
      }}
    >
      <div
        style={{
          fontFamily: TEXT_FONT,
          fontSize: 42,
          fontWeight: 700,
          lineHeight: 1.12,
          color: "#FFFFFF",
          textAlign: "center",
          letterSpacing: 0,
          maxWidth: "92%",
          padding: "16px 26px",
          backgroundColor: "rgba(0, 0, 0, 0.84)",
          border: "1px solid rgba(255, 255, 255, 0.22)",
          borderRadius: 4,
        }}
      >
        {text}
      </div>
    </AbsoluteFill>
  );
};

const LetterboxContext: React.FC<{
  text: string;
  durationInFrames: number;
  barHeight: number;
}> = ({ text, durationInFrames, barHeight }) => {
  const frame = useCurrentFrame();
  return (
    <AbsoluteFill
      style={{
        height: barHeight,
        justifyContent: "center",
        alignItems: "center",
        opacity: textOpacity(frame, durationInFrames),
      }}
    >
      <div
        style={{
          fontFamily: TEXT_FONT,
          fontSize: 46,
          fontWeight: 700,
          lineHeight: 1.12,
          color: "#FFFFFF",
          textAlign: "center",
          letterSpacing: 0,
          maxWidth: "86%",
          padding: "12px 8px",
          borderBottom: "2px solid rgba(255, 255, 255, 0.72)",
        }}
      >
        {text}
      </div>
    </AbsoluteFill>
  );
};

const ReplayLabel: React.FC<{
  durationInFrames: number;
  barHeight: number;
}> = ({ durationInFrames, barHeight }) => {
  const frame = useCurrentFrame();
  return (
    <AbsoluteFill
      style={{
        height: barHeight,
        justifyContent: "center",
        alignItems: "center",
        opacity: textOpacity(frame, durationInFrames),
      }}
    >
      <div
        style={{
          fontFamily: TEXT_FONT,
          fontSize: 26,
          fontWeight: 700,
          lineHeight: 1,
          color: "rgba(255, 255, 255, 0.88)",
          letterSpacing: 0,
          padding: "9px 14px",
          borderTop: "1px solid rgba(255, 255, 255, 0.52)",
          borderBottom: "1px solid rgba(255, 255, 255, 0.52)",
        }}
      >
        REPLAY
      </div>
    </AbsoluteFill>
  );
};

const ReplayFlash: React.FC = () => {
  const frame = useCurrentFrame();
  const opacity = interpolate(frame, [0, 2, 6], [0.22, 0.1, 0], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });
  return <AbsoluteFill style={{backgroundColor: "#FFFFFF", opacity}} />;
};

/* ------------------------------------------------------------- component */
export const AlcarazEdit: React.FC<AlcarazEditProps> = ({
  sourceSrc,
  sourceWidth,
  sourceHeight,
  clips,
  hookText,
  contextText,
  analysisText,
  muteSource,
  showChannelBranding,
  showSubscribeCue,
  channelHandle,
  markStartInFrames,
  markAnchor,
  channelMarkCover,
}) => {
  const segments = planSegments(clips, ALCARAZ_EDIT_FPS);
  const source = sourceSrc.startsWith("http") ? sourceSrc : staticFile(sourceSrc);
  const fittedSource = fitSourceInsideCanvas(sourceWidth, sourceHeight);
  const contextFrames = Math.min(
    Math.round(CONTEXT_SECONDS * ALCARAZ_EDIT_FPS),
    Math.max(1, totalDurationInFrames(segments)),
  );
  const topLetterboxHeight = Math.max(
    0,
    Math.floor((ALCARAZ_EDIT_HEIGHT - fittedSource.height) / 2),
  );
  const hasSafeLetterbox = topLetterboxHeight >= MIN_SAFE_LETTERBOX_HEIGHT;
  const markFrames = channelMarkFrames(
    Math.max(1, totalDurationInFrames(segments)),
    ALCARAZ_EDIT_FPS,
  );
  const cueFrames = subscribeCueFrames(
    Math.max(1, totalDurationInFrames(segments)),
    ALCARAZ_EDIT_FPS,
  );
  const markStart = channelMarkStartFrame(
    markStartInFrames,
    markFrames,
    Math.max(1, totalDurationInFrames(segments)),
  );
  const cueStart = subscribeCueStartFrame(
    Math.max(1, totalDurationInFrames(segments)),
    cueFrames,
    markStart,
    markFrames,
  );
  const openingText = contextText || hookText;
  const analysisFrames = Math.min(
    Math.round(ANALYSIS_CALLOUT_SECONDS * ALCARAZ_EDIT_FPS),
    Math.max(1, totalDurationInFrames(segments)),
  );
  const analysisStart = analysisText
    ? analysisCalloutStartFrame(
        Math.max(1, totalDurationInFrames(segments)),
        analysisFrames,
        [
          {start: 0, duration: openingText ? contextFrames : 0},
          ...(showChannelBranding
            ? [{start: markStart, duration: markFrames}]
            : []),
          ...(showSubscribeCue
            ? [{start: cueStart, duration: cueFrames}]
            : []),
        ],
      )
    : null;

  return (
    <AbsoluteFill style={{ backgroundColor: "#000000" }}>
      <Series>
        {segments.map((segment, index) => (
          <Series.Sequence
            key={index}
            durationInFrames={segment.durationInFrames}
            premountFor={PREMOUNT_FRAMES}
          >
            <AbsoluteFill
              style={{
                alignItems: "center",
                justifyContent: "center",
                overflow: "hidden",
              }}
            >
              <OffthreadVideo
                src={source}
                trimBefore={segment.mediaTrimBeforeFrame}
                trimAfter={segment.mediaTrimAfterFrame}
                muted={muteSource}
                playbackRate={segment.playbackRate}
                style={{
                  width: fittedSource.width,
                  height: fittedSource.height,
                  objectFit: "contain",
                  flex: "0 0 auto",
                }}
              />
              {segment.overlayText ? (
                <Sequence
                  durationInFrames={Math.min(
                    segment.durationInFrames,
                    Math.round(CLIP_OVERLAY_SECONDS * ALCARAZ_EDIT_FPS),
                  )}
                  layout="none"
                >
                  <ClipOverlay
                    text={segment.overlayText}
                    durationInFrames={Math.min(
                      segment.durationInFrames,
                      Math.round(CLIP_OVERLAY_SECONDS * ALCARAZ_EDIT_FPS),
                    )}
                  />
                </Sequence>
              ) : null}
              {segment.role === "replay" && hasSafeLetterbox ? (
                <>
                  <Sequence durationInFrames={7} layout="none">
                    <ReplayFlash />
                  </Sequence>
                  <Sequence
                    durationInFrames={Math.min(
                      segment.durationInFrames,
                      Math.round(REPLAY_LABEL_SECONDS * ALCARAZ_EDIT_FPS),
                    )}
                    layout="none"
                  >
                    <ReplayLabel
                      barHeight={topLetterboxHeight}
                      durationInFrames={Math.min(
                        segment.durationInFrames,
                        Math.round(REPLAY_LABEL_SECONDS * ALCARAZ_EDIT_FPS),
                      )}
                    />
                  </Sequence>
                </>
              ) : null}
            </AbsoluteFill>
          </Series.Sequence>
        ))}
      </Series>

      {openingText && hasSafeLetterbox ? (
        <Sequence durationInFrames={contextFrames} layout="none">
          <LetterboxContext
            text={openingText}
            durationInFrames={contextFrames}
            barHeight={topLetterboxHeight}
          />
        </Sequence>
      ) : null}

      {analysisText && analysisStart !== null ? (
        <Sequence
          from={analysisStart}
          durationInFrames={analysisFrames}
          layout="none"
        >
          {hasSafeLetterbox ? (
            <LetterboxContext
              text={analysisText}
              durationInFrames={analysisFrames}
              barHeight={topLetterboxHeight}
            />
          ) : (
            <ClipOverlay text={analysisText} durationInFrames={analysisFrames} />
          )}
        </Sequence>
      ) : null}

      {showChannelBranding && channelMarkCover === null ? (
        <Sequence
          from={markStart}
          durationInFrames={markFrames}
          layout="none"
        >
          <ChannelMark
            playbackRate={channelMarkFrameScale(markFrames)}
            topOffset={channelMarkTopOffset(
              topLetterboxHeight,
              ALCARAZ_EDIT_HEIGHT,
              CHANNEL_MARK_HEIGHT,
              markAnchor,
            )}
          />
        </Sequence>
      ) : showChannelBranding && channelMarkCover !== null ? (
        /* Another creator's mark was taken out of these pixels, so ours stands
           in its place rather than on the letterbox bar. The plate is what
           makes an imperfect repair shippable: it is on for exactly as long as
           the mark it replaced, because a repair is only hidden for the frames
           something is covering it. */
        <Sequence
          {...coverWindowInFrames(channelMarkCover, ALCARAZ_EDIT_FPS)}
          layout="none"
        >
          <AbsoluteFill>
            {channelMarkCover.opaque ? (
              <div
                style={{
                  position: "absolute",
                  left: channelMarkCover.x,
                  top: channelMarkCover.y,
                  width: channelMarkCover.width,
                  height: channelMarkCover.height,
                  backgroundColor: PLATE,
                }}
              />
            ) : null}
            <div
              style={{
                position: "absolute",
                ...coverPlacement(
                  channelMarkCover,
                  CHANNEL_MARK_HEIGHT,
                  MARK.bandWidth,
                ),
              }}
            >
              <ChannelMark
                playbackRate={channelMarkFrameScale(
                  coverWindowInFrames(channelMarkCover, ALCARAZ_EDIT_FPS)
                    .durationInFrames,
                )}
                topOffset={0}
              />
            </div>
          </AbsoluteFill>
        </Sequence>
      ) : !showChannelBranding && channelMarkCover?.opaque ? (
        /* A repair may require an opaque plate over disturbed pixels. Keep that
           safety cover, but never put the channel's mark on a TikTok render. */
        <Sequence
          {...coverWindowInFrames(channelMarkCover, ALCARAZ_EDIT_FPS)}
          layout="none"
        >
          <div
            style={{
              position: "absolute",
              left: channelMarkCover.x,
              top: channelMarkCover.y,
              width: channelMarkCover.width,
              height: channelMarkCover.height,
              backgroundColor: PLATE,
            }}
          />
        </Sequence>
      ) : null}

      {/* The ask. Placed against the sign-off's window rather than beside it,
          so the two never share seconds; see subscribeCue for the rule. It is
          anchored to the opposite edge from the tag as a second guard, because
          a short edit can still force them together in time. */}
      {showSubscribeCue ? (
        <Sequence from={cueStart} durationInFrames={cueFrames} layout="none">
          <AlcarazSubscribe
            durationInFrames={cueFrames}
            height={SUBSCRIBE_CUE_HEIGHT}
            handle={channelHandle}
            topOffset={channelMarkTopOffset(
              topLetterboxHeight,
              ALCARAZ_EDIT_HEIGHT,
              SUBSCRIBE_CUE_HEIGHT,
              markAnchor === "bottom" ? "top" : "bottom",
            )}
          />
        </Sequence>
      ) : null}
    </AbsoluteFill>
  );
};

export default AlcarazEdit;
