"""Generate the tiny media fixtures with FFmpeg. Deterministic; safe to re-run.

Usage: python tests/fixtures/make_fixtures.py
"""
from __future__ import annotations

import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
BPM = 120  # music fixture tempo; beats fall every 0.5 s starting at t=0


def ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


def main() -> None:
    # Landscape clip with a tone, 4 s.
    ffmpeg(
        "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=4",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=4",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "30", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "64k", "-shortest", str(HERE / "clip_landscape.mp4"),
    )
    # Portrait clip with no audio stream, 4 s.
    ffmpeg(
        "-f", "lavfi", "-i", "smptebars=size=360x640:rate=30:duration=4",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "30", "-pix_fmt", "yuv420p",
        "-an", str(HERE / "clip_portrait.mp4"),
    )
    # Still image, 4:3.
    ffmpeg(
        "-f", "lavfi", "-i", "mandelbrot=size=800x600:rate=1",
        "-frames:v", "1", "-q:v", "5", str(HERE / "photo.jpg"),
    )
    # Music stand-in: a decaying 60 Hz kick on every beat plus a quiet pad, 16 s.
    period = 60 / BPM
    expr = f"0.9*sin(2*PI*60*t)*exp(-14*mod(t\\,{period}))+0.05*sin(2*PI*220*t)"
    ffmpeg(
        "-f", "lavfi", "-i", f"aevalsrc={expr}:sample_rate=44100:duration=16",
        "-c:a", "libmp3lame", "-b:a", "64k", str(HERE / "music_120bpm.mp3"),
    )


if __name__ == "__main__":
    main()
