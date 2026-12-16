"""Milestone 0: check a rendered file against the Reel output requirements.

Renderer-agnostic, so the same check judges ffmpeg-skill and the fallback.
Usage: python spike/check_output.py <video.mp4> [--duration 15] [--tolerance 0.1]
Exits 1 if any check fails.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys


def probe(path: str) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", path],
        check=True, capture_output=True, text=True,
    ).stdout
    return json.loads(out)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("video")
    ap.add_argument("--duration", type=float)
    ap.add_argument("--tolerance", type=float, default=0.1)
    args = ap.parse_args()

    info = probe(args.video)
    v = next((s for s in info["streams"] if s["codec_type"] == "video"), None)
    a = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
    dur = float(info["format"]["duration"])
    checks: list[tuple[str, bool, str]] = []
    if v is None:
        checks.append(("video stream", False, "missing"))
    else:
        checks += [
            ("resolution 1080x1920", (v["width"], v["height"]) == (1080, 1920), f'{v["width"]}x{v["height"]}'),
            ("30 fps", v["avg_frame_rate"] in ("30/1", "30000/1000"), v["avg_frame_rate"]),
            ("H.264 High", v["codec_name"] == "h264" and v.get("profile") == "High", f'{v["codec_name"]} {v.get("profile")}'),
            ("yuv420p", v["pix_fmt"] == "yuv420p", v["pix_fmt"]),
        ]
    checks.append((
        "AAC 48 kHz stereo",
        bool(a) and a["codec_name"] == "aac" and a["sample_rate"] == "48000" and a["channels"] == 2,
        f'{a["codec_name"]} {a["sample_rate"]} Hz {a["channels"]}ch' if a else "no audio stream",
    ))
    if args.duration is not None:
        checks.append((f"duration {args.duration}s +/-{args.tolerance}", abs(dur - args.duration) <= args.tolerance, f"{dur:.3f}s"))

    for name, ok, got in checks:
        print(f'{"PASS" if ok else "FAIL"}  {name}: {got}')
    return 0 if all(ok for _, ok, _ in checks) else 1


if __name__ == "__main__":
    sys.exit(main())
