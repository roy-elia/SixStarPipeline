// Node render bridge for the Python pipeline.
//
// Reads a job JSON file, refreshes a persistent Remotion bundle cache, renders
// the requested composition to a local MP4, and prints one JSON result line to
// stdout: {"status":"success","outputPath":...,"durationInFrames":n} or
// {"status":"error","message":...}. Non-zero exit on error.
//
// The config file (remotion.config.ts) does not apply to these Node APIs, so
// the tailwind override and overwrite are set here.

import { readFileSync, rmSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { bundle } from "@remotion/bundler";
import { renderMedia, selectComposition } from "@remotion/renderer";
import { enableTailwind } from "@remotion/tailwind-v4";

/** @param {Record<string, unknown>} payload */
const emit = (payload) => process.stdout.write(JSON.stringify(payload) + "\n");

// Remotion merges inputProps over the composition defaults key by key, so a
// misspelled or renamed key is silently dropped and the default is rendered
// instead. That would hand the reviewer a plausible-looking but wrong video, so
// every received key has to exist in the composition's own defaultProps.
/**
 * @param {Record<string, unknown>} received
 * @param {Record<string, unknown>} defaults
 * @param {string} label
 */
const assertKnownKeys = (received, defaults, label) => {
  if (received === null || typeof received !== "object") {
    throw new Error(`${label} must be an object`);
  }
  if (defaults === null || typeof defaults !== "object") {
    throw new Error(`composition defaults for ${label} are unavailable`);
  }
  const unknown = Object.keys(received).filter(
    (key) => !Object.prototype.hasOwnProperty.call(defaults, key),
  );
  if (unknown.length > 0) {
    throw new Error(
      `${label} contains unknown key(s) [${unknown.join(", ")}]; ` +
        "Remotion would have rendered the composition defaults instead",
    );
  }
};

/**
 * @param {Record<string, unknown>} inputProps
 * @param {Record<string, unknown>} defaultProps
 */
const assertInputPropsMatchDefaults = (inputProps, defaultProps) => {
  assertKnownKeys(inputProps, defaultProps, "inputProps");
  if (!("clips" in inputProps)) {
    return;
  }
  const clips = inputProps.clips;
  if (!Array.isArray(clips)) {
    throw new Error("inputProps.clips must be an array");
  }
  const defaultClips = defaultProps.clips;
  if (!Array.isArray(defaultClips) || defaultClips.length === 0) {
    throw new Error("composition defaults expose no clip shape to validate");
  }
  clips.forEach((clip, index) => {
    assertKnownKeys(clip, defaultClips[0], `inputProps.clips[${index}]`);
  });
};

const main = async () => {
  const jobPath = process.argv[2];
  if (!jobPath) {
    throw new Error("usage: node renderEdit.mjs <job.json>");
  }

  const job = JSON.parse(readFileSync(jobPath, "utf8"));
  const {
    compositionId,
    outputPath,
    publicDir,
    inputProps = {},
    timeoutMs,
    concurrency,
    bundleCacheDir,
    videoBitrate,
    encodingMaxRate,
    encodingBufferSize,
    x264Preset,
  } = job;

  if (!compositionId || !outputPath) {
    throw new Error("job requires compositionId and outputPath");
  }

  const scriptDir = path.dirname(fileURLToPath(import.meta.url));
  const entryPoint = path.resolve(scriptDir, "..", "src", "index.ts");

  // A cached bundle retains the previous per-run publicDir symlink. The Python
  // service serializes renders and constrains bundleCacheDir to this project,
  // so replacing only this cache entry is safe and avoids stale source media.
  if (bundleCacheDir) {
    rmSync(path.join(bundleCacheDir, "public"), { recursive: true, force: true });
  }

  // staticFile() resolves against the bundled public directory. For pipeline
  // renders, Python downloads source.mp4 into a per-run directory and passes it
  // here as publicDir, so the bundle must be built with that directory.
  const serveUrl = await bundle({
    entryPoint,
    webpackOverride: enableTailwind,
    ...(publicDir ? { publicDir } : {}),
    ...(bundleCacheDir ? { outDir: bundleCacheDir } : {}),
    enableCaching: true,
    symlinkPublicDir: true,
  });

  const composition = await selectComposition({
    serveUrl,
    id: compositionId,
    inputProps,
  });

  assertInputPropsMatchDefaults(inputProps, composition.defaultProps);

  // colorSpace defaults to "default", which tags the output BT.601 (ffprobe
  // reports color_space=bt470bg) with unknown primaries and transfer, while the
  // TikTok sources are limited-range BT.709. Players and the platform
  // transcoders then apply the wrong YUV->RGB matrix and range, so the upload
  // came back with shifted colour and crushed contrast against its own source.
  // jpegQuality defaults to 80: Chromium re-compresses every frame before it
  // ever reaches the encoder, measured here at ~43 dB PSNR against the
  // lossless frame. The footage is already soft enough without paying that.
  await renderMedia({
    composition,
    serveUrl,
    codec: "h264",
    colorSpace: "bt709",
    jpegQuality: 100,
    outputLocation: outputPath,
    inputProps,
    overwrite: true,
    ...(videoBitrate ? { videoBitrate } : {}),
    ...(encodingMaxRate ? { encodingMaxRate } : {}),
    ...(encodingBufferSize ? { encodingBufferSize } : {}),
    ...(x264Preset ? { x264Preset } : {}),
    ...(timeoutMs ? { timeoutInMilliseconds: timeoutMs } : {}),
    ...(concurrency ? { concurrency } : {}),
  });

  emit({
    status: "success",
    outputPath,
    durationInFrames: composition.durationInFrames,
  });
};

main().catch((error) => {
  emit({
    status: "error",
    message: String(error && error.stack ? error.stack : error),
  });
  process.exit(1);
});
