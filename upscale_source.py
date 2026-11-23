"""Real-ESRGAN source rescue worker, run inside the isolated VSR environment.

Standalone by necessity: this executes under ``.venv-vsr`` (torch + MPS/CUDA),
which does not have the pipeline's own dependencies installed, so it imports
nothing from the repository. The pipeline drives it through
``services.source_upscaler`` and reads one JSON result line from stdout, the
same contract ``watermark/scripts/renderEdit.mjs`` uses.

The architecture below is SRVGGNetCompact, matching the published
``realesr-general-x4v3`` checkpoint (num_feat=64, num_conv=32, upscale=4). It is
written out rather than imported from ``basicsr``/``realesrgan`` because those
packages do not build against torch 2.x.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

import torch
import torch.nn as nn
import torch.nn.functional as F

#: The checkpoint is a fixed x4 model; the pipeline resamples to its own target.
MODEL_UPSCALE = 4


class SRVGGNetCompact(nn.Module):
    """Compact VGG-style super-resolution net with a nearest-neighbour residual."""

    def __init__(
        self,
        num_in_ch: int = 3,
        num_out_ch: int = 3,
        num_feat: int = 64,
        num_conv: int = 32,
        upscale: int = MODEL_UPSCALE,
    ) -> None:
        super().__init__()
        self.upscale = upscale
        body: list[nn.Module] = [
            nn.Conv2d(num_in_ch, num_feat, 3, 1, 1),
            nn.PReLU(num_parameters=num_feat),
        ]
        for _ in range(num_conv):
            body.append(nn.Conv2d(num_feat, num_feat, 3, 1, 1))
            body.append(nn.PReLU(num_parameters=num_feat))
        body.append(nn.Conv2d(num_feat, num_out_ch * upscale * upscale, 3, 1, 1))
        self.body = nn.ModuleList(body)
        self.upsampler = nn.PixelShuffle(upscale)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        out = x
        for layer in self.body:
            out = layer(out)
        return self.upsampler(out) + F.interpolate(
            x, scale_factor=self.upscale, mode="nearest"
        )


def load_model(weights: Path, device: str, fp16: bool) -> SRVGGNetCompact:
    model = SRVGGNetCompact()
    # weights_only: the checkpoint is an operator-supplied download, so the
    # loader must never be allowed to unpickle arbitrary code.
    payload = torch.load(weights, map_location="cpu", weights_only=True)
    state = payload.get("params") or payload.get("params_ema") or payload
    model.load_state_dict(state, strict=True)
    model = model.eval().to(device)
    return model.to(torch.float16) if fp16 else model


def probe(ffprobe: str, path: Path) -> tuple[int, int, str]:
    raw = subprocess.run(
        [
            ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
            "stream=width,height,r_frame_rate", "-of", "csv=p=0", str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip().split(",")
    return int(raw[0]), int(raw[1]), raw[2]


def resolve_device(requested: str) -> str:
    if requested != "auto":
        return requested
    if torch.cuda.is_available():
        return "cuda"
    if torch.backends.mps.is_available():
        return "mps"
    return "cpu"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--model", required=True, type=Path)
    parser.add_argument("--target-width", required=True, type=int)
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--ffprobe", default="ffprobe")
    parser.add_argument("--device", default="auto")
    parser.add_argument("--fp16", action="store_true")
    args = parser.parse_args()

    width, height, frame_rate = probe(args.ffprobe, args.input)
    if width >= args.target_width:
        raise SystemExit(
            f"source is already {width}px wide, at or above the "
            f"{args.target_width}px rescue target"
        )

    # Preserve the source aspect exactly; H.264 needs even dimensions.
    out_w = args.target_width
    out_h = round(out_w * height / width / 2) * 2
    device = resolve_device(args.device)
    fp16 = args.fp16 and device != "cpu"
    dtype = torch.float16 if fp16 else torch.float32
    model = load_model(args.model, device, fp16)

    decode = subprocess.Popen(
        [args.ffmpeg, "-v", "error", "-i", str(args.input),
         "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        stdout=subprocess.PIPE,
    )
    # Second input carries the original audio through untouched; "?" keeps a
    # silent source from failing the map.
    encode = subprocess.Popen(
        [args.ffmpeg, "-y", "-v", "error",
         "-f", "rawvideo", "-pix_fmt", "rgb24",
         "-s", f"{out_w}x{out_h}", "-r", frame_rate, "-i", "-",
         "-i", str(args.input),
         "-map", "0:v:0", "-map", "1:a:0?", "-c:a", "copy",
         "-c:v", "libx264", "-crf", "16", "-preset", "medium",
         "-pix_fmt", "yuv420p", "-colorspace", "bt709",
         "-color_primaries", "bt709", "-color_trc", "bt709",
         "-movflags", "+faststart", str(args.output)],
        stdin=subprocess.PIPE,
    )

    frame_bytes = width * height * 3
    frames = 0
    started = time.perf_counter()
    try:
        while True:
            raw = decode.stdout.read(frame_bytes)
            if len(raw) < frame_bytes:
                break
            frame = torch.frombuffer(bytearray(raw), dtype=torch.uint8)
            frame = frame.reshape(height, width, 3).permute(2, 0, 1)
            frame = frame.unsqueeze(0).to(dtype).div_(255).to(device)
            with torch.no_grad():
                enlarged = model(frame)
            enlarged = F.interpolate(
                enlarged.float(), size=(out_h, out_w), mode="bicubic",
                align_corners=False,
            )
            enlarged = enlarged.clamp_(0, 1).mul_(255).round_()
            enlarged = enlarged.to(torch.uint8).cpu().squeeze(0).permute(1, 2, 0)
            encode.stdin.write(enlarged.numpy().tobytes())
            frames += 1
    finally:
        if encode.stdin is not None:
            encode.stdin.close()
        encode.wait()
        decode.wait()

    if frames == 0:
        raise SystemExit("decoded no frames from the source")

    elapsed = time.perf_counter() - started
    sys.stdout.write(
        json.dumps(
            {
                "status": "success",
                "outputPath": str(args.output),
                "frames": frames,
                "width": out_w,
                "height": out_h,
                "device": device,
                "fp16": fp16,
                "elapsedSeconds": round(elapsed, 1),
            }
        )
        + "\n"
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as error:  # noqa: BLE001 - reported as JSON to the caller
        sys.stdout.write(
            json.dumps({"status": "error", "message": str(error)}) + "\n"
        )
        raise SystemExit(1) from error
