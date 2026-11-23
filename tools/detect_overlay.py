#!/usr/bin/env python
"""Find screen-fixed overlays in a clip: where they are and when.

The repair needs a box and a time window, and picking those by hand does not
scale past one clip. The discriminator is the same one the repair relies on: an
overlay is burned into screen space and holds still, while the scene pans
underneath it. Pixels that are persistently brighter than their surroundings, at
the same coordinates, over many frames, are an overlay. Court lines and kit
smear across pixels as the camera moves and wash out.

Prints one candidate per line and a ready-to-run box/window. Detects; it does
not judge whether removal is permitted - that is the rights ledger's job.

Streams through a pipe, writes nothing to disk.
Needs cv2 + numpy (here: .venv-vsr/bin/python).
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess

import cv2
import numpy as np

FFMPEG = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
FFPROBE = shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"


def probe(path: str) -> dict:
    raw = subprocess.run(
        [FFPROBE, "-v", "error", "-select_streams", "v:0", "-count_packets",
         "-show_entries", "stream=width,height,r_frame_rate,nb_read_packets",
         "-of", "json", path], capture_output=True, text=True, check=True).stdout
    s = json.loads(raw)["streams"][0]
    num, _, den = s.get("r_frame_rate", "0/1").partition("/")
    return {"w": int(s["width"]), "h": int(s["height"]),
            "fps": float(num) / float(den or 1),
            "frames": int(s.get("nb_read_packets", 0))}


def frames(path: str, w: int, h: int):
    proc = subprocess.Popen(
        [FFMPEG, "-v", "error", "-i", path, "-f", "rawvideo", "-pix_fmt", "bgr24", "-"],
        stdout=subprocess.PIPE, bufsize=w * h * 3 * 4)
    size = w * h * 3
    try:
        while True:
            buf = proc.stdout.read(size)
            if len(buf) < size:
                break
            yield np.frombuffer(buf, np.uint8).reshape(h, w, 3)
    finally:
        proc.stdout.close()
        proc.wait()


def lifted(frame: np.ndarray, lift: int, scale: int = 16) -> np.ndarray:
    """Pixels brighter than their local surroundings and not strongly coloured.

    Background comes from a downscale/upscale rather than a median filter: a
    median big enough to ignore a wordmark costs about a second per frame at
    this resolution, which is far too slow to scan whole clips.
    """
    h, w = frame.shape[:2]
    grey = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    small = cv2.resize(grey, (max(1, w // scale), max(1, h // scale)), interpolation=cv2.INTER_AREA)
    bg = cv2.resize(small, (w, h), interpolation=cv2.INTER_LINEAR)
    c = frame.astype(np.int16)
    desat = (c.max(axis=2) - c.min(axis=2)) < 70
    return ((grey.astype(np.int16) - bg.astype(np.int16)) > lift) & desat


def main() -> int:
    p = argparse.ArgumentParser(description="Locate screen-fixed overlays.")
    p.add_argument("--input", required=True)
    p.add_argument("--lift", type=int, default=40)
    p.add_argument("--persistence", type=float, default=0.75,
                   help="share of frames WITHIN the sliding window a pixel must be lit")
    p.add_argument("--window-seconds", type=float, default=1.5,
                   help="length of the sliding window screen-fixedness is judged over")
    p.add_argument("--min-area", type=int, default=250)
    p.add_argument("--pad", type=int, default=18, help="padding added to the reported box")
    p.add_argument("--json")
    args = p.parse_args()

    info = probe(args.input)
    w, h, fps = info["w"], info["h"], info["fps"]
    hw, hh = w // 2, h // 2

    # Persistence over a SLIDING window, not the whole clip. A mark that is up
    # for five seconds of a thirty second clip is lit on 16% of frames, so a
    # whole-clip threshold filters it out and leaves only permanent furniture -
    # on the reference clip that returned the player's own UI chrome and missed
    # the watermark completely. Within its own few seconds the same mark is
    # present on nearly every frame.
    win = max(8, int(round(args.window_seconds * fps)))
    stride = max(1, win // 3)
    ring: list[np.ndarray] = []
    hits: list[tuple] = []          # (frame_index, x, y, w, h) at half scale
    n = 0
    for fr in frames(args.input, w, h):
        m = lifted(fr, args.lift)
        ring.append(cv2.resize(m.astype(np.uint8), (hw, hh), interpolation=cv2.INTER_AREA))
        if len(ring) > win:
            ring.pop(0)
        if len(ring) == win and n % stride == 0:
            frac = np.mean(np.stack(ring), axis=0)
            fixed = (frac >= args.persistence).astype(np.uint8)
            fixed = cv2.morphologyEx(fixed, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
            cnt, _lab, stats, _cent = cv2.connectedComponentsWithStats(fixed, 8)
            for c in range(1, cnt):
                x, y, bw, bh, area = stats[c]
                if area < args.min_area // 4 or bw > 0.9 * hw or bh > 0.9 * hh:
                    continue
                hits.append((n - win // 2, int(x), int(y), int(bw), int(bh)))
        n += 1
    if not n:
        print("no frames decoded")
        return 2

    # Merge detections that overlap in space into one candidate with a span.
    cands = []
    for fi, x, y, bw, bh in hits:
        placed = False
        for d in cands:
            if (x < d["x1"] + 12 and x + bw > d["x0"] - 12
                    and y < d["y1"] + 12 and y + bh > d["y0"] - 12):
                d["x0"], d["y0"] = min(d["x0"], x), min(d["y0"], y)
                d["x1"], d["y1"] = max(d["x1"], x + bw), max(d["y1"], y + bh)
                d["first"], d["last"] = min(d["first"], fi), max(d["last"], fi)
                d["n"] += 1
                placed = True
                break
        if not placed:
            cands.append({"x0": x, "y0": y, "x1": x + bw, "y1": y + bh,
                          "first": fi, "last": fi, "n": 1})

    print(f"{args.input}")
    print(f"  {w}x{h}  {n} frames  {fps:g} fps   (window {win}f, persistence {args.persistence})")
    out = []
    for d in cands:
        bx = int(max(0, d["x0"] * 2 - args.pad))
        by = int(max(0, d["y0"] * 2 - args.pad))
        bw2 = int(min(w - bx, (d["x1"] - d["x0"]) * 2 + 2 * args.pad))
        bh2 = int(min(h - by, (d["y1"] - d["y0"]) * 2 + 2 * args.pad))
        if bw2 * bh2 < args.min_area:
            continue
        start, end = d["first"] / fps, d["last"] / fps
        span = (d["last"] - d["first"]) / max(n - 1, 1)
        out.append({"box": [bx, by, bw2, bh2],
                    "start_s": round(max(0.0, start), 2), "end_s": round(end, 2),
                    "clip_fraction": round(span, 3),
                    "permanent": bool(span > 0.85),
                    "centre_frac": [round((bx + bw2 / 2) / w, 3), round((by + bh2 / 2) / h, 3)]})
    out.sort(key=lambda d: (d["permanent"], -(d["box"][2] * d["box"][3])))
    if not out:
        print("  no screen-fixed overlay found")
    for d in out:
        kind = "permanent (likely UI/furniture)" if d["permanent"] else "TRANSIENT <- candidate mark"
        print(f"  box={d['box'][0]},{d['box'][1]},{d['box'][2]},{d['box'][3]}  "
              f"on {d['start_s']:6.2f}..{d['end_s']:6.2f}s  "
              f"({d['clip_fraction'] * 100:5.1f}% of clip)  "
              f"centre=({d['centre_frac'][0]:.2f},{d['centre_frac'][1]:.2f})  {kind}")
    cands = out
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump({"input": args.input, "w": w, "h": h, "fps": fps,
                       "frames": n, "candidates": cands}, fh, indent=2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
