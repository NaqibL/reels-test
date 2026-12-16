"""ffprobe metadata, keyframes for the planner, and upright JPEG copies of photos."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from pydantic import BaseModel

KEYFRAME_EDGE = 512
MAX_KEYFRAMES = 20
RENDER_IMAGE_EDGE = 4320
HDR_TRANSFERS = {"smpte2084", "arib-std-b67"}


class ProbeError(Exception):
    pass


class MediaInfo(BaseModel):
    width: int  # as displayed, after rotation
    height: int
    duration: float | None = None
    fps: float | None = None
    rotation: int = 0
    has_audio: bool = False
    hdr: bool = False


def run(args: list[str], timeout: int = 600) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(args, check=True, capture_output=True, text=True, timeout=timeout)
    except subprocess.CalledProcessError as exc:
        tail = (exc.stderr or "").strip().splitlines()[-3:]
        raise ProbeError(f"{Path(args[0]).name} failed: {' | '.join(tail) or exc.returncode}") from None
    except subprocess.TimeoutExpired:
        raise ProbeError(f"{Path(args[0]).name} timed out after {timeout} s") from None


def _fraction(value: str | None) -> float | None:
    if not value or value in ("0/0", "N/A"):
        return None
    num, _, den = value.partition("/")
    return float(num) / float(den or 1) if float(den or 1) else None


def probe_video(src: str) -> MediaInfo:
    """Duration, displayed size, rotation, frame rate and audio presence of a video."""
    out = run(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", src], timeout=120).stdout
    data = json.loads(out)
    video = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"
                  and not s.get("disposition", {}).get("attached_pic")), None)
    if video is None:
        raise ProbeError("no video stream found")
    rotation = 0
    for side in video.get("side_data_list", []):
        if "rotation" in side:
            rotation = int(round(float(side["rotation"])))
    if not rotation and video.get("tags", {}).get("rotate"):
        rotation = int(video["tags"]["rotate"])
    rotation %= 360
    width, height = int(video["width"]), int(video["height"])
    if rotation in (90, 270):
        width, height = height, width
    duration = data.get("format", {}).get("duration") or video.get("duration")
    return MediaInfo(
        width=width, height=height, rotation=rotation,
        duration=float(duration) if duration else None,
        fps=_fraction(video.get("avg_frame_rate")) or _fraction(video.get("r_frame_rate")),
        has_audio=any(s.get("codec_type") == "audio" for s in data.get("streams", [])),
        hdr=video.get("color_transfer") in HDR_TRANSFERS,
    )


def keyframe_times(duration: float) -> list[float]:
    """One per second for short clips; 20 evenly spread for clips over 20 s."""
    if duration <= 0:
        return [0.0]
    if duration <= MAX_KEYFRAMES:
        times = [i + 0.5 for i in range(int(duration))] or [duration / 2]
    else:
        step = duration / MAX_KEYFRAMES
        times = [step * (i + 0.5) for i in range(MAX_KEYFRAMES)]
    return [round(min(t, max(duration - 0.05, 0)), 2) for t in times]


def tonemap_filter() -> str:
    """HDR (PQ or HLG) to SDR BT.709."""
    return ("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=tonemap=hable:desat=0,"
            "zscale=t=bt709:m=bt709:r=tv,format=yuv420p")


def extract_keyframes(src: str, info: MediaInfo, out_dir: Path, stem: str) -> list[tuple[float, Path]]:
    """Small JPEGs for the planner, with the source time of each."""
    frames: list[tuple[float, Path]] = []
    scale = f"scale={KEYFRAME_EDGE}:{KEYFRAME_EDGE}:force_original_aspect_ratio=decrease:force_divisible_by=2"
    vf = f"{tonemap_filter()},{scale}" if info.hdr else scale
    for i, t in enumerate(keyframe_times(info.duration or 0)):
        dest = out_dir / f"{stem}_{i:02d}.jpg"
        run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-ss", f"{t:.2f}", "-i", src,
             "-frames:v", "1", "-vf", vf, "-q:v", "5", str(dest)], timeout=120)
        if dest.exists():
            frames.append((t, dest))
    if not frames:
        raise ProbeError("could not read any frame from the video")
    return frames


def prepare_image(src: Path, render_copy: Path, small_copy: Path) -> MediaInfo:
    """Write an upright JPEG for rendering (HEIC included) and a 512 px copy for the planner."""
    from PIL import Image, ImageOps

    try:
        import pillow_heif

        pillow_heif.register_heif_opener()
    except ImportError:  # HEIC then fails below with a clear message
        pass
    try:
        with Image.open(src) as im:
            im = ImageOps.exif_transpose(im).convert("RGB")
            im.thumbnail((RENDER_IMAGE_EDGE, RENDER_IMAGE_EDGE))
            # Even dimensions keep the 4:2:0 encoder happy.
            im = im.crop((0, 0, im.width - im.width % 2, im.height - im.height % 2))
            im.save(render_copy, "JPEG", quality=95)
            width, height = im.size
            im.thumbnail((KEYFRAME_EDGE, KEYFRAME_EDGE))
            im.save(small_copy, "JPEG", quality=85)
    except Exception as exc:
        raise ProbeError(f"could not read the image: {exc}") from None
    return MediaInfo(width=width, height=height)
