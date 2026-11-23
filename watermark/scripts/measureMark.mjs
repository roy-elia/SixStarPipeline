/**
 * Measure the sign-off's lockup in a rendered still.
 *
 * The design targets a 24px cap height in the 1080x1920 canvas, on one line.
 * That is a claim about pixels, so it gets checked against pixels rather than
 * against the constants that were supposed to produce it. A second band means
 * something is rendering that should not be.
 *
 * Usage: node scripts/measureMark.mjs <png> [alphaThreshold] [x0..x1]
 *
 * The third argument restricts the ROW-BAND scan to a column range, which is
 * how the cap height gets measured without the bar — it overshoots the caps
 * top and bottom, so any row band that contains it reports the bar's height
 * instead. The column scan always spans the full width, so the ink span and
 * the per-run widths it reports describe the whole lockup either way. The
 * output labels which scope each section was measured over.
 *
 * Bad arguments exit non-zero rather than measuring something else: an x range
 * past the image width used to alias into later rows and report a plausible
 * wrong band, and an unparseable range or threshold used to report "bands: 0",
 * which this header says means nothing is rendering. A tool whose whole job is
 * to check a pixel claim has to fail loudly or not at all.
 *
 * The PNG is decoded here rather than through pngjs. The plan reached for
 * pngjs, but node_modules is a symlink to the main checkout and installing
 * into it to measure a still would leave the pipeline's tree dirty. A
 * non-interlaced 8-bit PNG is zlib plus five filter cases, so it is cheaper to
 * read it than to take the dependency.
 */
import { readFileSync } from "node:fs";
import { inflateSync } from "node:zlib";

/* ------------------------------------------------------------ png decode */

/**
 * Channels per pixel, by PNG colour type.
 *
 * A Map rather than an object literal so the lookup is typed: `colorType` is
 * read out of the file and can be anything, and indexing an object literal
 * with it is an unchecked `any` under checkJs.
 *
 * @type {Map<number, number>}
 */
const CHANNELS = new Map([
  [0, 1],
  [2, 3],
  [3, 1],
  [4, 2],
  [6, 4],
]);

/**
 * @param {number} a
 * @param {number} b
 * @param {number} c
 * @returns {number}
 */
const paeth = (a, b, c) => {
  const p = a + b - c;
  const pa = Math.abs(p - a);
  const pb = Math.abs(p - b);
  const pc = Math.abs(p - c);
  if (pa <= pb && pa <= pc) return a;
  return pb <= pc ? b : c;
};

/**
 * Decode a non-interlaced 8-bit PNG to {width, height, data} in RGBA order.
 *
 * @param {Buffer} buffer
 * @returns {{width: number, height: number, data: Buffer}}
 */
const readPng = (buffer) => {
  if (buffer.readUInt32BE(0) !== 0x89504e47) {
    throw new Error("not a PNG");
  }
  let width = 0;
  let height = 0;
  let depth = 0;
  let colorType = 0;
  /** @type {Buffer[]} */
  const idat = [];
  let offset = 8;
  while (offset < buffer.length) {
    const length = buffer.readUInt32BE(offset);
    const type = buffer.toString("ascii", offset + 4, offset + 8);
    const body = buffer.subarray(offset + 8, offset + 8 + length);
    if (type === "IHDR") {
      width = body.readUInt32BE(0);
      height = body.readUInt32BE(4);
      depth = body[8];
      colorType = body[9];
      if (depth !== 8) throw new Error(`unsupported bit depth ${depth}`);
      if (body[12] !== 0) throw new Error("interlaced PNGs not supported");
    } else if (type === "IDAT") {
      idat.push(body);
    } else if (type === "IEND") {
      break;
    }
    offset += length + 12;
  }

  const channels = CHANNELS.get(colorType);
  if (!channels || colorType === 3) {
    throw new Error(`unsupported colour type ${colorType}`);
  }
  const raw = inflateSync(Buffer.concat(idat));
  const stride = width * channels;
  const out = Buffer.alloc(width * height * 4);
  let prior = Buffer.alloc(stride);

  for (let y = 0; y < height; y++) {
    const filter = raw[y * (stride + 1)];
    const line = Buffer.from(
      raw.subarray(y * (stride + 1) + 1, (y + 1) * (stride + 1)),
    );
    for (let x = 0; x < stride; x++) {
      const left = x >= channels ? line[x - channels] : 0;
      const up = prior[x];
      const upLeft = x >= channels ? prior[x - channels] : 0;
      if (filter === 1) line[x] = (line[x] + left) & 0xff;
      else if (filter === 2) line[x] = (line[x] + up) & 0xff;
      else if (filter === 3) line[x] = (line[x] + ((left + up) >> 1)) & 0xff;
      else if (filter === 4)
        line[x] = (line[x] + paeth(left, up, upLeft)) & 0xff;
      else if (filter !== 0) throw new Error(`bad filter ${filter}`);
    }
    for (let x = 0; x < width; x++) {
      const s = x * channels;
      const d = (y * width + x) << 2;
      if (channels >= 3) {
        out[d] = line[s];
        out[d + 1] = line[s + 1];
        out[d + 2] = line[s + 2];
        out[d + 3] = channels === 4 ? line[s + 3] : 255;
      } else {
        out[d] = out[d + 1] = out[d + 2] = line[s];
        out[d + 3] = channels === 2 ? line[s + 1] : 255;
      }
    }
    prior = line;
  }
  return { width, height, data: out };
};

/* --------------------------------------------------------------- measure */

const USAGE = "usage: node scripts/measureMark.mjs <png> [threshold] [x0..x1]";

/**
 * Report a bad argument and stop, rather than measuring something adjacent.
 *
 * @param {string} message
 * @returns {never}
 */
const die = (message) => {
  console.error(`measureMark: ${message}`);
  console.error(USAGE);
  process.exit(1);
};

const [, , file, thresholdArg, rangeArg] = process.argv;
if (!file) {
  die("no PNG given");
}
const threshold = Number(thresholdArg ?? 40);
if (!Number.isFinite(threshold)) {
  die(`threshold "${thresholdArg}" is not a number`);
}

const png = readPng(readFileSync(file));

/** Pull an x0..x1 pair into the image, or fail loudly. */
const readRange = () => {
  if (rangeArg === undefined) {
    return { from: 0, to: png.width - 1, scoped: false };
  }
  const parts = rangeArg.split("..");
  if (parts.length !== 2) {
    return die(`x range "${rangeArg}" is not of the form x0..x1`);
  }
  const from = Number(parts[0]);
  const to = Number(parts[1]);
  if (!Number.isFinite(from) || !Number.isFinite(to)) {
    return die(`x range "${rangeArg}" has a non-numeric endpoint`);
  }
  // Clamped, not trusted: inkAt indexes a flat buffer, so an x past the width
  // silently wraps into a later row and the band it reports is a fiction.
  const clamp = (/** @type {number} */ v) =>
    Math.min(png.width - 1, Math.max(0, Math.trunc(v)));
  const lo = clamp(from);
  const hi = clamp(to);
  if (lo > hi) {
    return die(
      `x range "${rangeArg}" is empty after clamping to 0..${png.width - 1}`,
    );
  }
  return { from: lo, to: hi, scoped: true };
};

const { from: xFrom, to: xTo, scoped } = readRange();

/**
 * A pixel counts as ink when it is both opaque enough and bright enough.
 *
 * @param {number} x
 * @param {number} y
 * @returns {boolean}
 */
const inkAt = (x, y) => {
  const i = (png.width * y + x) << 2;
  const alpha = png.data[i + 3];
  const luma =
    0.299 * png.data[i] + 0.587 * png.data[i + 1] + 0.114 * png.data[i + 2];
  return alpha > threshold && luma > threshold;
};

/**
 * Collapse a boolean array into its runs of true, as [start, end] pairs.
 *
 * @param {boolean[]} flags
 * @returns {[number, number][]}
 */
const runsOf = (flags) => {
  /** @type {[number, number][]} */
  const runs = [];
  /** @type {number | null} */
  let start = null;
  for (let i = 0; i < flags.length; i++) {
    if (flags[i] && start === null) start = i;
    else if (!flags[i] && start !== null) {
      runs.push([start, i - 1]);
      start = null;
    }
  }
  if (start !== null) runs.push([start, flags.length - 1]);
  return runs;
};

/** @type {boolean[]} */
const rowInked = [];
for (let y = 0; y < png.height; y++) {
  let count = 0;
  for (let x = xFrom; x <= xTo; x++) {
    if (inkAt(x, y)) count++;
  }
  rowInked.push(count > 0);
}
const bands = runsOf(rowInked);

/** @type {boolean[]} */
const colInked = [];
for (let x = 0; x < png.width; x++) {
  let count = 0;
  for (let y = 0; y < png.height; y++) {
    if (inkAt(x, y)) count++;
  }
  colInked.push(count > 0);
}
const columns = runsOf(colInked);

const bandScope = scoped ? `x ${xFrom}..${xTo}` : "full width";
console.log(`${file} (${png.width}x${png.height}, threshold ${threshold})`);
console.log(`  bands: ${bands.length}  [rows scanned over ${bandScope}]`);
for (const [top, bottom] of bands) {
  console.log(`  band y ${top}..${bottom}  height ${bottom - top + 1}`);
}
for (let i = 1; i < bands.length; i++) {
  console.log(`  gap ${i}: ${bands[i][0] - bands[i - 1][1] - 1}px`);
}
if (columns.length > 0) {
  const left = columns[0][0];
  const right = columns[columns.length - 1][1];
  console.log(`  column runs: ${columns.length}  [columns always full width]`);
  console.log(`  ink spans x ${left}..${right}  width ${right - left + 1}`);
  for (const [from, to] of columns.slice(0, 20)) {
    console.log(`    run x ${from}..${to}  width ${to - from + 1}`);
  }
}
