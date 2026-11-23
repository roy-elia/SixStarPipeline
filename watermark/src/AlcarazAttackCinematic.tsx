import React from "react";
import {
  AbsoluteFill,
  Easing,
  interpolate,
  random,
  spring,
  useCurrentFrame,
  useVideoConfig,
} from "remotion";
import { loadFont } from "@remotion/google-fonts/Anton";
import {
  DEEP,
  FIRE_TEXT_GRADIENT,
  GOLD,
  GOLD_HI,
  ORANGE,
  RED,
} from "./brandPalette.ts";

/**
 * AlcarazAttackCinematic — transparent logo sting / watermark for @alcarazattack.
 *
 * Story: "the smash draws the line."
 *   0–14   anticipation: drifting embers + two racket-whoosh light slashes
 *   8–22   an optic-yellow ball rockets in from the left on a fiery comet
 *          trail (multi-ghost motion blur, speed lines, spin)
 *  22      IMPACT: flash core, anamorphic flare, double shockwave, spark fan,
 *          clay-dust debris, camera shake + punch-zoom + chromatic aberration
 *  22–48   the trail solidifies into a gradient divider line; ALCARAZ rises
 *          out of the line, ATTACK drops out of it (masked per-letter springs)
 *  54–66   @ALCARAZATTACK handle tracks in below
 *  60–164  settle: sheen sweeps across the type, ball glow pulses, embers rise
 * 164–180  outro: scale down + blur + fade
 *
 * Everything is deterministic (remotion random()/sin of frame), no CSS
 * animations, no external assets. Designed for alpha output (ProRes 4444).
 */

const { fontFamily } = loadFont();

/* --------------------------------------------------------------- timeline */
export const CINEMATIC_DURATION = 180;
const ENTRY_START = 8;
const IMPACT = 22;
const SHEEN_START = 64;
const SHEEN_PERIOD = 80;

/* --------------------------------------------------------------- geometry */
const LOCK_W = 640;
const BALL_R = 44;
const TITLE_SIZE = 148;

/* ---------------------------------------------------------------- easings */
const EASE_OUT = Easing.bezier(0.16, 1, 0.3, 1);
const EASE_IO = Easing.bezier(0.65, 0, 0.35, 1);

/** interpolate clamped on both ends, with optional easing. */
const cmap = (
  input: number,
  inRange: readonly [number, number],
  outRange: readonly [number, number],
  easing?: (n: number) => number,
): number =>
  interpolate(input, inRange as [number, number], outRange as [number, number], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
    ...(easing ? { easing } : {}),
  });

/* ================================================================= embers */

const Embers: React.FC<{ frame: number }> = ({ frame }) => {
  const N = 16;
  return (
    <div style={{ position: "absolute", inset: 0, pointerEvents: "none" }}>
      {Array.from({ length: N }).map((_, i) => {
        const seed = (k: string) => random(`ember-${i}-${k}`);
        const period = 80 + seed("p") * 70;
        const phase = seed("ph") * period;
        const prog = ((frame + phase) % period) / period;
        const baseX = -560 + seed("x") * 1120;
        const startY = 230 + seed("y") * 130;
        const y = startY - prog * (380 + seed("h") * 160);
        const x = baseX + Math.sin(prog * Math.PI * 2 * (1 + seed("s")) + phase) * 26;
        const size = 2.5 + seed("sz") * 3.5;
        const op = Math.sin(prog * Math.PI) * (0.3 + seed("o") * 0.4);
        const col = i % 3 === 0 ? GOLD_HI : i % 3 === 1 ? ORANGE : "#FFAA33";
        return (
          <div
            key={i}
            style={{
              position: "absolute",
              left: "50%",
              top: "50%",
              transform: `translate(${x}px, ${y}px)`,
              width: size,
              height: size,
              borderRadius: "50%",
              background: col,
              opacity: op,
              boxShadow: `0 0 ${6 + size * 2}px ${col}`,
              filter: "blur(0.6px)",
            }}
          />
        );
      })}
    </div>
  );
};

/* ============================================================ whoosh slashes */

const Slash: React.FC<{
  frame: number;
  from: number;
  to: number;
  angle: number;
  reverse?: boolean;
  yOffset: number;
}> = ({ frame, from, to, angle, reverse, yOffset }) => {
  if (frame < from || frame > to + 2) return null;
  const p = cmap(frame, [from, to], [0, 1], EASE_IO);
  const travel = interpolate(p, [0, 1], reverse ? [1100, -1100] : [-1100, 1100]);
  const op = Math.sin(p * Math.PI) * 0.75;
  return (
    <div
      style={{
        position: "absolute",
        left: "50%",
        top: "50%",
        width: 0,
        height: 0,
        transform: `translateY(${yOffset}px) rotate(${angle}deg)`,
        pointerEvents: "none",
      }}
    >
      {/* soft glow band */}
      <div
        style={{
          position: "absolute",
          left: -450 + travel,
          top: -16,
          width: 900,
          height: 32,
          opacity: op * 0.45,
          background:
            "linear-gradient(90deg, transparent 0%, rgba(255,170,60,0.7) 50%, transparent 100%)",
          filter: "blur(12px)",
          borderRadius: 16,
        }}
      />
      {/* hot core */}
      <div
        style={{
          position: "absolute",
          left: -380 + travel,
          top: -2.5,
          width: 760,
          height: 5,
          opacity: op,
          background:
            "linear-gradient(90deg, transparent 0%, rgba(255,233,176,0.95) 50%, transparent 100%)",
          filter: "blur(1.5px)",
          borderRadius: 4,
        }}
      />
    </div>
  );
};

/* ============================================================= tennis ball */

const TennisBall: React.FC<{
  squash: number;
  glow: number;
  rot: number;
}> = ({ squash, glow, rot }) => {
  return (
    <div style={{ position: "relative", width: BALL_R * 2, height: BALL_R * 2 }}>
      {/* warm halo */}
      <div
        style={{
          position: "absolute",
          inset: -(26 + glow * 22),
          borderRadius: "50%",
          background: `radial-gradient(circle, rgba(255,190,80,${(0.38 + glow * 0.45).toFixed(3)}) 0%, rgba(255,120,20,0.18) 48%, rgba(255,90,0,0) 72%)`,
          filter: `blur(${16 + glow * 14}px)`,
          pointerEvents: "none",
        }}
      />
      {/* body */}
      <div
        style={{
          position: "absolute",
          inset: 0,
          borderRadius: "50%",
          transform: `scale(${squash}, ${1 / squash})`,
          background:
            "radial-gradient(circle at 34% 30%, #FBFFB0 0%, #F4FF7A 30%, #D7E94A 62%, #9EB325 88%, #7C9018 100%)",
          boxShadow:
            `inset -12px -14px 24px rgba(95,115,0,0.6),` +
            `inset 10px 12px 20px rgba(255,255,220,0.55),` +
            `0 0 ${18 + glow * 26}px rgba(255,180,60,${(0.5 + glow * 0.4).toFixed(3)})`,
        }}
      >
        {/* fuzz rim */}
        <div
          style={{
            position: "absolute",
            inset: -2,
            borderRadius: "50%",
            border: "2px solid rgba(244,255,140,0.45)",
            filter: "blur(2px)",
          }}
        />
        {/* seams (rotate with flight spin) */}
        <svg
          width={BALL_R * 2}
          height={BALL_R * 2}
          viewBox="0 0 88 88"
          style={{
            position: "absolute",
            inset: 0,
            overflow: "visible",
            transform: `rotate(${rot}deg)`,
          }}
        >
          <path
            d="M12 11 C 33 30, 33 58, 12 77"
            fill="none"
            stroke="#FFFFFF"
            strokeWidth={4.6}
            strokeLinecap="round"
            opacity={0.95}
          />
          <path
            d="M76 11 C 55 30, 55 58, 76 77"
            fill="none"
            stroke="#FFFFFF"
            strokeWidth={4.6}
            strokeLinecap="round"
            opacity={0.95}
          />
        </svg>
      </div>
    </div>
  );
};

/* ============================================================== impact FX */

const ImpactFlash: React.FC<{ frame: number }> = ({ frame }) => {
  if (frame < IMPACT - 1 || frame > IMPACT + 18) return null;
  const core = cmap(frame, [IMPACT - 1, IMPACT + 7], [1, 0], EASE_OUT);
  const soft = cmap(frame, [IMPACT - 1, IMPACT + 14], [0.85, 0], EASE_OUT);
  return (
    <>
      <div
        style={{
          position: "absolute",
          left: -210,
          top: -210,
          width: 420,
          height: 420,
          borderRadius: "50%",
          opacity: soft,
          background:
            "radial-gradient(circle, rgba(255,200,110,0.85) 0%, rgba(255,130,20,0.35) 45%, rgba(255,100,0,0) 70%)",
          filter: "blur(14px)",
        }}
      />
      <div
        style={{
          position: "absolute",
          left: -110,
          top: -110,
          width: 220,
          height: 220,
          borderRadius: "50%",
          opacity: core,
          background:
            "radial-gradient(circle, rgba(255,252,240,1) 0%, rgba(255,225,150,0.9) 38%, rgba(255,160,40,0) 70%)",
          filter: "blur(6px)",
        }}
      />
    </>
  );
};

const AnamorphicFlare: React.FC<{ frame: number }> = ({ frame }) => {
  if (frame < IMPACT - 1 || frame > IMPACT + 12) return null;
  const w = cmap(frame, [IMPACT - 1, IMPACT + 9], [260, 1750], EASE_OUT);
  const op = cmap(frame, [IMPACT - 1, IMPACT + 11], [0.95, 0]);
  return (
    <>
      {/* horizontal streak */}
      <div
        style={{
          position: "absolute",
          left: -w / 2,
          top: -2,
          width: w,
          height: 4,
          opacity: op,
          background:
            "linear-gradient(90deg, transparent 0%, rgba(255,190,90,0.85) 22%, rgba(255,250,235,1) 50%, rgba(255,190,90,0.85) 78%, transparent 100%)",
          filter: "blur(1.2px)",
          borderRadius: 3,
        }}
      />
      <div
        style={{
          position: "absolute",
          left: -w / 2,
          top: -26,
          width: w,
          height: 52,
          opacity: op * 0.5,
          background:
            "linear-gradient(90deg, transparent 0%, rgba(255,150,50,0.6) 35%, rgba(255,210,130,0.8) 50%, rgba(255,150,50,0.6) 65%, transparent 100%)",
          filter: "blur(16px)",
          borderRadius: 26,
        }}
      />
      {/* vertical streak */}
      <div
        style={{
          position: "absolute",
          left: -2,
          top: -150,
          width: 4,
          height: 300,
          opacity: op * 0.7,
          background:
            "linear-gradient(180deg, transparent 0%, rgba(255,240,210,0.95) 50%, transparent 100%)",
          filter: "blur(1.5px)",
        }}
      />
    </>
  );
};

const Shockwave: React.FC<{ frame: number }> = ({ frame }) => {
  if (frame < IMPACT || frame > IMPACT + 24) return null;
  const SIZE = 360;
  const p1 = cmap(frame, [IMPACT, IMPACT + 16], [0, 1], EASE_OUT);
  const o1 = cmap(frame, [IMPACT, IMPACT + 16], [0.9, 0]);
  const p2 = cmap(frame, [IMPACT + 3, IMPACT + 20], [0, 1], EASE_OUT);
  const o2 = cmap(frame, [IMPACT + 3, IMPACT + 20], [0.6, 0]);
  const ring = (p: number, o: number, border: string, shadow: string, scaleMax: number, key: string) => (
    <div
      key={key}
      style={{
        position: "absolute",
        left: -SIZE / 2,
        top: -SIZE / 2,
        width: SIZE,
        height: SIZE,
        borderRadius: "50%",
        opacity: o,
        transform: `scale(${0.16 + p * scaleMax})`,
        border,
        boxShadow: shadow,
      }}
    />
  );
  return (
    <>
      {ring(p1, o1, "5px solid rgba(255,190,80,0.95)", "0 0 26px rgba(255,150,40,0.7), inset 0 0 22px rgba(255,120,0,0.4)", 1.15, "r1")}
      {ring(p2, o2, "2px solid rgba(255,225,150,0.9)", "0 0 12px rgba(255,200,110,0.5)", 1.7, "r2")}
    </>
  );
};

const Sparks: React.FC<{ frame: number }> = ({ frame }) => {
  if (frame < IMPACT || frame > IMPACT + 16) return null;
  const N = 16;
  return (
    <>
      {Array.from({ length: N }).map((_, i) => {
        const seed = (k: string) => random(`spark-${i}-${k}`);
        const ang = (i / N) * Math.PI * 2 + seed("a") * 0.35;
        const dist = cmap(frame, [IMPACT, IMPACT + 13], [24, 130 + seed("d") * 110], EASE_OUT);
        const op = cmap(frame, [IMPACT, IMPACT + 12], [0.95, 0]);
        const len = 22 + seed("l") * 30;
        return (
          <div
            key={i}
            style={{
              position: "absolute",
              left: Math.cos(ang) * dist,
              top: Math.sin(ang) * dist,
              width: len,
              height: 3,
              opacity: op,
              transform: `rotate(${ang}rad)`,
              transformOrigin: "0% 50%",
              borderRadius: 2,
              background: `linear-gradient(90deg, ${GOLD_HI}, ${ORANGE} 65%, rgba(232,52,28,0))`,
              boxShadow: `0 0 8px rgba(255,170,60,${(op * 0.8).toFixed(3)})`,
            }}
          />
        );
      })}
    </>
  );
};

const DustBurst: React.FC<{ frame: number }> = ({ frame }) => {
  if (frame < IMPACT || frame > IMPACT + 34) return null;
  const N = 24;
  const p = cmap(frame, [IMPACT, IMPACT + 30], [0, 1], EASE_OUT);
  const colors = [RED, ORANGE, GOLD_HI, "#B33A12", "#FF8A3C"];
  return (
    <>
      {Array.from({ length: N }).map((_, i) => {
        const seed = (k: string) => random(`dust-${i}-${k}`);
        const ang = seed("a") * Math.PI * 2;
        const dirX = Math.cos(ang) * (0.7 + seed("vx") * 0.3);
        const dirY = Math.sin(ang) * 0.7 - 0.35; // bias upward
        const dist = 150 + seed("d") * 270;
        const x = dirX * dist * p;
        const y = dirY * dist * p + 190 * p * p; // gravity sag
        const size = 3 + seed("s") * 6;
        const isRect = seed("shape") > 0.5;
        const rot = (seed("r") - 0.5) * 720 * p;
        const op = Math.pow(1 - p, 1.3) * 0.9;
        const col = colors[i % colors.length];
        return (
          <div
            key={i}
            style={{
              position: "absolute",
              left: x,
              top: y,
              width: isRect ? size * 2.2 : size,
              height: size,
              borderRadius: isRect ? 2 : "50%",
              transform: `rotate(${rot}deg)`,
              background: col,
              opacity: op,
              boxShadow: `0 0 6px rgba(255,140,50,${(op * 0.6).toFixed(3)})`,
              filter: seed("b") > 0.6 ? "blur(1px)" : undefined,
            }}
          />
        );
      })}
    </>
  );
};

/* ================================================================== words */

const Word: React.FC<{
  text: string;
  /** 1 = rises out of the divider (top word), -1 = drops out of it (bottom). */
  dir: 1 | -1;
  frame: number;
  fps: number;
  letterSpacing: number;
  sheenDelay: number;
}> = ({ text, dir, frame, fps, letterSpacing, sheenDelay }) => {
  const letters = text.split("");
  const n = letters.length;

  // sheen: a brightness wave travelling across the letters, looping
  const sheenLocal =
    frame < SHEEN_START ? -1 : (frame - SHEEN_START - sheenDelay + SHEEN_PERIOD * 10) % SHEEN_PERIOD;
  const sweepPos =
    sheenLocal < 0 ? -99 : interpolate(sheenLocal, [0, 18], [-2.5, n + 2.5], {
      extrapolateLeft: "clamp",
      extrapolateRight: "clamp",
    });

  return (
    <div
      style={{
        overflow: "hidden",
        paddingTop: dir === 1 ? 56 : 0,
        paddingBottom: dir === -1 ? 56 : 0,
        paddingLeft: 40,
        paddingRight: 40,
        marginLeft: -40,
        marginRight: -40,
      }}
    >
      <div
        style={{
          display: "flex",
          fontFamily,
          fontSize: TITLE_SIZE,
          lineHeight: 1,
          letterSpacing,
          whiteSpace: "pre",
        }}
      >
        {letters.map((ch, i) => {
          const idxFromRight = n - 1 - i;
          const delay = IMPACT + 2 + idxFromRight * 1.3;
          const lp = spring({
            frame: frame - delay,
            fps,
            config: { damping: 13, stiffness: 240, mass: 1 },
            durationInFrames: 16,
          });
          const ty = (1 - lp) * 118 * dir;
          const blur = cmap(frame - delay, [0, 8], [7, 0]);
          const op = cmap(frame - delay, [0, 5], [0, 1]);

          const d = i - sweepPos;
          const sheenGain = sweepPos < -50 ? 0 : Math.exp((-d * d) / 1.8);
          const bright = 1 + sheenGain * 1.15;

          const filters: string[] = [];
          if (blur > 0.05) filters.push(`blur(${blur.toFixed(2)}px)`);
          if (bright > 1.01) filters.push(`brightness(${bright.toFixed(3)})`);

          return (
            <span
              key={i}
              style={{
                display: "inline-block",
                transform: `translateY(${ty.toFixed(2)}%)`,
                opacity: op,
                filter: filters.length ? filters.join(" ") : undefined,
                backgroundImage: FIRE_TEXT_GRADIENT,
                WebkitBackgroundClip: "text",
                backgroundClip: "text",
                color: "transparent",
                textShadow: `0 3px 0 ${DEEP}, 0 6px 5px rgba(90,15,0,0.55), 0 0 26px rgba(255,150,45,${(0.22 + sheenGain * 0.3).toFixed(3)})`,
              }}
            >
              {ch}
            </span>
          );
        })}
      </div>
    </div>
  );
};

/* ============================================================== component */

export const AlcarazAttackCinematic: React.FC = () => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();

  /* ------------------------------------------------ ball flight (spring) */
  const flight = (f: number) =>
    spring({
      frame: f - ENTRY_START,
      fps,
      config: { damping: 13, stiffness: 170, mass: 1 },
      durationInFrames: 30,
    });
  const pos = (f: number) => {
    const p = flight(f);
    return {
      x: interpolate(p, [0, 1], [-1500, 0]),
      y: Math.pow(1 - p, 1.6) * -170,
    };
  };
  const { x: ballX, y: ballY } = pos(frame);
  const prev = pos(frame - 1);
  const velX = ballX - prev.x;
  const velY = ballY - prev.y;
  const speed = Math.hypot(velX, velY);
  const travelAngle =
    speed > 2 ? Math.atan2(velY, velX) * (180 / Math.PI) * cmap(speed, [2, 10], [0.3, 1]) : 0;

  const ballRot = interpolate(flight(frame), [0, 1], [-620, 0]);

  // squash on contact, aligned with travel via the group rotation
  const squashIn = cmap(frame, [IMPACT - 3, IMPACT], [1, 1.24], EASE_OUT);
  const squashOut = cmap(frame, [IMPACT, IMPACT + 9], [1.24, 1], EASE_OUT);
  const squash = frame < IMPACT ? squashIn : squashOut;

  const ballFlash = cmap(frame, [IMPACT - 1, IMPACT + 8], [1, 0], EASE_OUT);
  const pulseEnv = cmap(frame, [44, 64], [0, 1], EASE_IO);
  const pulse = pulseEnv * (Math.sin(((frame - 44) / fps) * Math.PI * 1.3) * 0.5 + 0.5) * 0.8;
  const glow = Math.min(1, ballFlash + pulse);

  const trailLen = Math.min(1000, Math.max(speed * 26, frame > ENTRY_START && frame < IMPACT ? 300 : 0));
  const trailOp = cmap(speed, [0.8, 10], [0, 0.95]);

  /* ----------------------------------------------------- divider + words */
  const lineW = cmap(frame, [IMPACT, IMPACT + 14], [0, LOCK_W], EASE_OUT);
  const lineOp = cmap(frame, [IMPACT, IMPACT + 6], [0, 1]);

  const handleOp = cmap(frame, [54, 66], [0, 1], EASE_IO);
  const handleLS = cmap(frame, [54, 74], [22, 10], EASE_OUT);
  const handleY = cmap(frame, [54, 66], [14, 0], EASE_OUT);

  /* -------------------------------------------------------- camera moves */
  const t = frame - IMPACT;
  const decay = t < 0 ? 0 : Math.exp(-t / 7);
  const shakeX = decay * (Math.sin(t * 1.9) * 7 + Math.sin(t * 3.7 + 1) * 4);
  const shakeY = decay * (Math.sin(t * 2.3 + 2) * 6 + Math.sin(t * 4.1) * 3);
  const shakeRot = decay * Math.sin(t * 1.3 + 0.5) * 0.5;
  const punch = t < 0 ? 1 : 1 + 0.06 * Math.exp(-t / 9);

  const bobEnv = cmap(frame, [60, 86], [0, 1], EASE_IO);
  const bobY = Math.sin(((frame - 60) / fps) * Math.PI * 0.55) * 3.5 * bobEnv;

  // chromatic aberration spike on impact (drop-shadow fringing on alpha)
  const ca = cmap(frame, [IMPACT, IMPACT + 9], [5, 0], EASE_OUT);

  /* -------------------------------------------------------- global fades */
  const fadeIn = cmap(frame, [0, 8], [0, 1], EASE_IO);
  const fadeOut = cmap(frame, [CINEMATIC_DURATION - 16, CINEMATIC_DURATION - 1], [1, 0], EASE_IO);
  const fade = fadeIn * fadeOut;
  const outScale = interpolate(fadeOut, [0, 1], [0.96, 1]);
  const outBlur = (1 - fadeOut) * 5;

  const cameraFilters: string[] = [];
  if (frame >= IMPACT && ca > 0.15) {
    cameraFilters.push(`drop-shadow(${ca.toFixed(2)}px 0 0 rgba(255,30,60,0.55))`);
    cameraFilters.push(`drop-shadow(${(-ca).toFixed(2)}px 0 0 rgba(0,180,255,0.45))`);
  }
  if (outBlur > 0.1) cameraFilters.push(`blur(${outBlur.toFixed(2)}px)`);

  return (
    <AbsoluteFill>
      <AbsoluteFill
        style={{
          justifyContent: "center",
          alignItems: "center",
          opacity: fade,
          transform: `translate(${shakeX.toFixed(2)}px, ${(shakeY + bobY).toFixed(2)}px) rotate(${shakeRot.toFixed(3)}deg) scale(${(punch * outScale).toFixed(4)})`,
          filter: cameraFilters.length ? cameraFilters.join(" ") : undefined,
        }}
      >
        {/* anticipation whoosh slashes */}
        <Slash frame={frame} from={1} to={13} angle={-21} yOffset={-30} />
        <Slash frame={frame} from={4} to={16} angle={15} yOffset={40} reverse />

        {/* the lockup */}
        <div style={{ position: "relative" }}>
          <Embers frame={frame} />

          <div
            style={{
              position: "relative",
              display: "flex",
              flexDirection: "column",
              alignItems: "center",
              // optically recenter: ball overhangs to the right of the line
              marginRight: -BALL_R,
            }}
          >
            <Word
              text="ALCARAZ"
              dir={1}
              frame={frame}
              fps={fps}
              letterSpacing={4}
              sheenDelay={0}
            />

            {/* divider row: line + ball system + impact FX */}
            <div
              style={{
                position: "relative",
                width: LOCK_W,
                height: 8,
                marginTop: 16,
                marginBottom: 16,
                zIndex: 3,
              }}
            >
              {/* solidified trail line, drawing right -> left */}
              <div
                style={{
                  position: "absolute",
                  right: 0,
                  top: 0,
                  width: lineW,
                  height: 8,
                  opacity: lineOp,
                  borderRadius: 5,
                  background: `linear-gradient(90deg, rgba(232,52,28,0) 0%, ${RED} 12%, ${ORANGE} 55%, ${GOLD} 85%, ${GOLD_HI} 100%)`,
                  boxShadow:
                    "0 0 16px rgba(255,140,40,0.75), 0 0 38px rgba(255,90,0,0.4)",
                }}
              />
              {/* bright tip while the line draws */}
              {lineW > 4 && lineW < LOCK_W - 2 ? (
                <div
                  style={{
                    position: "absolute",
                    right: lineW - 5,
                    top: -3,
                    width: 14,
                    height: 14,
                    borderRadius: "50%",
                    background: GOLD_HI,
                    boxShadow: `0 0 14px ${GOLD_HI}`,
                  }}
                />
              ) : null}

              {/* anchor at the ball's resting center (right end of line) */}
              <div
                style={{
                  position: "absolute",
                  left: LOCK_W + 18,
                  top: "50%",
                  width: 0,
                  height: 0,
                }}
              >
                {/* motion-blur ghosts (fractional-frame samples -> streak) */}
                {frame < IMPACT + 4
                  ? [0.35, 0.7, 1.05, 1.4, 1.75, 2.1].map((k) => {
                      const gp = pos(frame - k);
                      const gOp = Math.max(0, 0.2 - k * 0.06) * cmap(speed, [2, 14], [0, 1]);
                      if (gOp < 0.02) return null;
                      return (
                        <div
                          key={k}
                          style={{
                            position: "absolute",
                            left: gp.x - BALL_R,
                            top: gp.y - BALL_R,
                            width: BALL_R * 2,
                            height: BALL_R * 2,
                            borderRadius: "50%",
                            opacity: gOp,
                            transform: `rotate(${travelAngle.toFixed(2)}deg) scale(1.7, 0.92)`,
                            background:
                              "radial-gradient(circle, rgba(244,255,122,0.9) 0%, rgba(215,233,74,0.5) 55%, rgba(215,233,74,0) 75%)",
                            filter: "blur(9px)",
                          }}
                        />
                      );
                    })
                  : null}

                {/* impact FX stack (behind the ball) */}
                <Shockwave frame={frame} />
                <Sparks frame={frame} />
                <DustBurst frame={frame} />

                {/* ball + comet trail group, rotated along travel direction */}
                <div
                  style={{
                    position: "absolute",
                    left: ballX,
                    top: ballY,
                    width: 0,
                    height: 0,
                    transform: `rotate(${travelAngle.toFixed(2)}deg)`,
                  }}
                >
                  {/* comet trail (extends to the left of travel) */}
                  {trailOp > 0.02 ? (
                    <>
                      <div
                        style={{
                          position: "absolute",
                          right: -BALL_R * 0.35,
                          top: -BALL_R * 0.92,
                          width: trailLen,
                          height: BALL_R * 1.84,
                          opacity: trailOp,
                          background:
                            "linear-gradient(90deg, rgba(232,52,28,0) 0%, rgba(232,52,28,0.5) 18%, rgba(255,106,0,0.85) 58%, rgba(255,185,60,0.95) 100%)",
                          maskImage:
                            "radial-gradient(135% 56% at 100% 50%, #000 26%, rgba(0,0,0,0.55) 55%, transparent 80%)",
                          WebkitMaskImage:
                            "radial-gradient(135% 56% at 100% 50%, #000 26%, rgba(0,0,0,0.55) 55%, transparent 80%)",
                          borderRadius: BALL_R,
                          filter: "blur(2px)",
                        }}
                      />
                      <div
                        style={{
                          position: "absolute",
                          right: 0,
                          top: -5,
                          width: trailLen * 0.72,
                          height: 10,
                          opacity: trailOp * 0.9,
                          background:
                            "linear-gradient(90deg, rgba(255,217,120,0) 0%, rgba(255,217,120,0.9) 75%, rgba(255,248,214,1) 100%)",
                          borderRadius: 6,
                          filter: "blur(3px)",
                        }}
                      />
                      {/* speed lines */}
                      {[
                        { dy: -56, len: 0.55, op: 0.5 },
                        { dy: 48, len: 0.48, op: 0.45 },
                        { dy: -20, len: 0.7, op: 0.35 },
                      ].map((s, i) => (
                        <div
                          key={i}
                          style={{
                            position: "absolute",
                            right: BALL_R * 0.6,
                            top: s.dy,
                            width: trailLen * s.len,
                            height: 2.5,
                            opacity: trailOp * s.op,
                            background:
                              "linear-gradient(90deg, rgba(255,200,110,0) 0%, rgba(255,220,150,0.9) 100%)",
                            borderRadius: 2,
                            filter: "blur(1px)",
                          }}
                        />
                      ))}
                    </>
                  ) : null}

                  {/* the ball itself */}
                  <div style={{ position: "absolute", left: -BALL_R, top: -BALL_R }}>
                    <TennisBall squash={squash} glow={glow} rot={ballRot} />
                  </div>
                </div>

                {/* light blooms ABOVE the ball */}
                <ImpactFlash frame={frame} />
                <AnamorphicFlare frame={frame} />
              </div>
            </div>

            <Word
              text="ATTACK"
              dir={-1}
              frame={frame}
              fps={fps}
              letterSpacing={22}
              sheenDelay={6}
            />

            {/* handle */}
            <div
              style={{
                display: "flex",
                alignItems: "center",
                gap: 18,
                marginTop: 26,
                opacity: handleOp,
                transform: `translateY(${handleY}px)`,
              }}
            >
              <div
                style={{
                  width: 54,
                  height: 2,
                  background: `linear-gradient(90deg, rgba(255,170,60,0), ${GOLD})`,
                }}
              />
              <div
                style={{
                  fontFamily,
                  fontSize: 30,
                  letterSpacing: handleLS,
                  color: "#FFD27A",
                  textShadow: "0 2px 3px rgba(90,15,0,0.5), 0 0 14px rgba(255,160,50,0.35)",
                }}
              >
                @ALCARAZATTACK
              </div>
              <div
                style={{
                  width: 54,
                  height: 2,
                  background: `linear-gradient(90deg, ${GOLD}, rgba(255,170,60,0))`,
                }}
              />
            </div>
          </div>
        </div>
      </AbsoluteFill>
    </AbsoluteFill>
  );
};

export default AlcarazAttackCinematic;
