"""Edit spec -> one FFmpeg command. A single pass and a single encode; deterministic.

CLI:  python -m app.render.build spec.json --asset a1=clip.mp4 --asset a2=photo.jpg -o out.mp4 [--preview]
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from ..spec import CROSSFADE_S, AssetInfo, Caption, EditSpec, Segment, validate_spec
from .probe import MediaInfo, probe_video, tonemap_filter

Mode = Literal["preview", "final"]
FPS = 30
XFADE_FRAMES = round(CROSSFADE_S * FPS)
PRE = XFADE_FRAMES // 2          # frames of the incoming clip shown before the boundary
POST = XFADE_FRAMES - PRE        # frames of the outgoing clip shown after it
ZOOM = 0.12
SAFE_TOP, SAFE_BOTTOM = 0.14, 0.20  # Instagram UI covers roughly these fractions of the frame
FONT_DIRS = ["/usr/share/fonts/opentype/inter", "/usr/share/fonts/truetype/inter",
             "/usr/share/fonts/truetype/dejavu"]
FONT_NAMES = {True: ["Inter-Bold.otf", "Inter-Bold.ttf", "DejaVuSans-Bold.ttf"],
              False: ["Inter-SemiBold.otf", "Inter-SemiBold.ttf", "DejaVuSans.ttf"]}


class RenderError(Exception):
    pass


class RenderAsset(BaseModel):
    src: str  # local path or presigned URL
    info: AssetInfo


def find_font(bold: bool) -> str:
    dirs = [d for d in [os.environ.get("REEL_FONT_DIR")] if d] + FONT_DIRS
    for name in FONT_NAMES[bold]:
        for d in dirs:
            path = Path(d) / name
            if path.is_file():
                return str(path)
    raise RenderError("no caption font found; install fonts-inter or set REEL_FONT_DIR")


class FramePlan(BaseModel):
    frames: list[int]     # nominal frames per segment
    xfade: list[bool]     # segment i fades in from segment i-1
    head: list[int]       # extra frames before the segment's nominal start
    tail: list[int]       # extra frames after its nominal end

    @property
    def total(self) -> int:
        return sum(self.frames)


def frame_plan(spec: EditSpec) -> FramePlan:
    """Quantise boundaries to frames from cumulative times, so rounding never drifts."""
    marks = [round(t * FPS) for t in spec.boundaries()]
    frames = [max(b - a, 1) for a, b in zip(marks, marks[1:])]
    n = len(frames)
    xfade = [False] * n
    for i in range(1, n):
        long_enough = frames[i] > XFADE_FRAMES and frames[i - 1] > XFADE_FRAMES
        xfade[i] = spec.segments[i].transition_in == "crossfade" and long_enough
    head = [PRE if xfade[i] else 0 for i in range(n)]
    tail = [POST if i + 1 < n and xfade[i + 1] else 0 for i in range(n)]
    return FramePlan(frames=frames, xfade=xfade, head=head, tail=tail)


def _geometry(src: str, out: str, w: int, h: int, seg: Segment, pre: str = "") -> list[str]:
    """Filter chains that turn [src] into a w x h picture labelled [out]."""
    if seg.fit == "cover":
        x = f"'min(max(iw*{seg.focus.x:.4f}-{w}/2,0),iw-{w})'"
        y = f"'min(max(ih*{seg.focus.y:.4f}-{h}/2,0),ih-{h})'"
        return [f"[{src}]{pre}scale={w}:{h}:force_original_aspect_ratio=increase:force_divisible_by=2,"
                f"crop={w}:{h}:{x}:{y}[{out}]"]
    bw, bh = w // 4 * 2 // 2, h // 4 * 2 // 2
    return [
        f"[{src}]{pre}split[{out}a][{out}b]",
        f"[{out}a]scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},boxblur=8:2,"
        f"scale={w}:{h},eq=brightness=-0.08[{out}bg]",
        f"[{out}b]scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2[{out}fg]",
        f"[{out}bg][{out}fg]overlay=(W-w)/2:(H-h)/2[{out}]",
    ]


def _caption_filters(captions: list[Caption], w: int, h: int, workdir: Path) -> list[str]:
    filters: list[str] = []
    scale = w / 1080
    for ci, cap in enumerate(captions):
        size = round((84 if cap.style == "title" else 56) * scale)
        font = find_font(bold=cap.style == "title")
        lines = textwrap.wrap(cap.text, width=max(int(0.86 * w / (size * 0.56)), 8))[:3]
        line_h = round(size * 1.25)
        block = line_h * len(lines)
        if cap.position == "top":
            y0 = round(h * (SAFE_TOP + 0.02))
        elif cap.position == "middle":
            y0 = (h - block) // 2
        else:
            y0 = round(h * (1 - SAFE_BOTTOM - 0.02)) - block
        fade = min(0.2, (cap.end - cap.start) / 2)
        alpha = f"max(0,min(1,min((t-{cap.start:.3f})/{fade:.3f},({cap.end:.3f}-t)/{fade:.3f})))"
        for li, line in enumerate(lines):
            textfile = workdir / f"caption_{ci}_{li}.txt"
            textfile.write_text(line, encoding="utf-8")
            filters.append(
                f"drawtext=fontfile='{font}':textfile='{textfile}':fontsize={size}:fontcolor=white:"
                f"borderw={max(round(size * 0.05), 1)}:bordercolor=black@0.6:"
                f"shadowx=0:shadowy={max(round(size * 0.04), 1)}:shadowcolor=black@0.45:"
                f"x=(w-text_w)/2:y={y0 + li * line_h}:"
                f"enable='between(t,{cap.start:.3f},{cap.end:.3f})':alpha='{alpha}'"
            )
    return filters


def build_command(
    spec: EditSpec,
    assets: dict[str, RenderAsset],
    out: Path,
    workdir: Path,
    mode: Mode = "final",
    music: str | None = None,
) -> list[str]:
    """The complete FFmpeg argument list (never a shell string)."""
    w, h = (spec.canvas.width, spec.canvas.height) if mode == "final" else (540, 960)
    plan = frame_plan(spec)
    total_s = plan.total / FPS
    inputs: list[str] = []
    chains: list[str] = []
    audio_parts: list[str] = []
    silent = spec.audio.mode == "silent"

    for i, seg in enumerate(spec.segments):
        asset = assets[seg.asset_id]
        length = plan.head[i] + plan.frames[i] + plan.tail[i]
        finish = (f"trim=end_frame={length},setpts=PTS-STARTPTS,setsar=1,format=yuv420p,settb=1/{FPS}[v{i}]")
        if seg.type == "video":
            wanted_start = float(seg.source_in) - plan.head[i] / FPS
            start = max(wanted_start, 0.0)
            missing_head = round((start - wanted_start) * FPS)
            inputs += ["-ss", f"{start:.4f}", "-t", f"{length / FPS + 1:.4f}", "-i", asset.src]
            pre = f"fps={FPS},"
            if asset.info.hdr:
                pre += f"scale='min(iw,2160)':-2,{tonemap_filter()},"
            chains += _geometry(f"{i}:v", f"g{i}", w, h, seg, pre)
            chains.append(f"[g{i}]tpad=start={missing_head}:start_mode=clone:stop_mode=clone:stop_duration=3,{finish}")
            if seg.keep_source_audio and asset.info.has_audio and not silent:
                dur = plan.frames[i] / FPS
                offset = float(seg.source_in) - start
                chains.append(
                    f"[{i}:a]atrim=start={offset:.4f},asetpts=PTS-STARTPTS,aresample=48000,"
                    f"aformat=sample_fmts=fltp:channel_layouts=stereo,apad,atrim=duration={dur:.4f},"
                    f"afade=t=in:d=0.02,afade=t=out:st={max(dur - 0.02, 0):.4f}:d=0.02[a{i}]"
                )
                audio_parts.append(f"[a{i}]")
                continue
        else:
            inputs += ["-i", asset.src]
            chains += _geometry(f"{i}:v", f"g{i}", w * 2, h * 2, seg)
            span = max(length - 1, 1)
            zoom = {"none": "1", "zoom_in": f"1+{ZOOM}*on/{span}", "zoom_out": f"{1 + ZOOM}-{ZOOM}*on/{span}"}[seg.motion]
            chains.append(
                f"[g{i}]zoompan=z='{zoom}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={length}:s={w}x{h}:fps={FPS},{finish}"
            )
        chains.append(f"anullsrc=r=48000:cl=stereo,atrim=duration={plan.frames[i] / FPS:.4f}[a{i}]")
        audio_parts.append(f"[a{i}]")

    # Join: runs of cuts are concatenated; a crossfade overlaps what came before with the next clip.
    counter = 0

    def flush(pending: list[str]) -> str:
        nonlocal counter
        if len(pending) == 1:
            return pending[0]
        counter += 1
        label = f"j{counter}"
        chains.append(f"{''.join(f'[{p}]' for p in pending)}concat=n={len(pending)}:v=1:a=0,settb=1/{FPS}[{label}]")
        return label

    pending = ["v0"]
    acc = plan.head[0] + plan.frames[0] + plan.tail[0]
    for i in range(1, len(spec.segments)):
        length = plan.head[i] + plan.frames[i] + plan.tail[i]
        if plan.xfade[i]:
            left = flush(pending)
            counter += 1
            label = f"j{counter}"
            chains.append(
                f"[{left}][v{i}]xfade=transition=fade:duration={XFADE_FRAMES / FPS:.4f}:"
                f"offset={(acc - XFADE_FRAMES) / FPS:.4f},settb=1/{FPS}[{label}]"
            )
            pending = [label]
            acc += length - XFADE_FRAMES
        else:
            pending.append(f"v{i}")
            acc += length
    joined = flush(pending)

    overlays = _caption_filters(spec.captions, w, h, workdir)
    if mode == "preview":
        overlays.append(
            f"drawtext=fontfile='{find_font(True)}':text=PREVIEW:fontsize=22:fontcolor=white@0.8:"
            "box=1:boxcolor=black@0.45:boxborderw=6:x=w-text_w-18:y=18"
        )
    chains.append(f"[{joined}]{','.join(overlays) or 'null'}[vout]")

    chains.append(f"{''.join(audio_parts)}concat=n={len(audio_parts)}:v=0:a=1[asrc]")
    audio_out = "asrc"
    if mode == "preview" and music and spec.audio.mode == "instagram_audio":
        # Stand-in for the Instagram track, which always plays from its start.
        music_index = len(spec.segments)
        inputs += ["-t", f"{total_s:.4f}", "-i", music]
        chains.append(f"[asrc]volume={spec.audio.video_volume / 100:.2f}[amain]")
        chains.append(
            f"[{music_index}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"volume={spec.audio.audio_volume / 100:.2f}[amusic]"
        )
        chains.append("[amain][amusic]amix=inputs=2:duration=first:normalize=0[amix]")
        audio_out = "amix"

    if mode == "final":
        video = ["-preset", "medium", "-crf", "18", "-maxrate", "12M", "-bufsize", "24M"]
        audio_rate = "192k"
    else:
        video = ["-preset", "veryfast", "-crf", "30", "-maxrate", "1200k", "-bufsize", "2400k"]
        audio_rate = "96k"
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", *inputs,
        "-filter_complex", ";".join(chains), "-map", "[vout]", "-map", f"[{audio_out}]",
        "-c:v", "libx264", "-profile:v", "high", "-pix_fmt", "yuv420p", "-r", str(FPS), "-g", str(FPS * 2), *video,
        "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
        "-c:a", "aac", "-b:a", audio_rate, "-ar", "48000", "-ac", "2",
        "-t", f"{total_s:.4f}", "-map_metadata", "-1", "-map_chapters", "-1",
        "-fflags", "+bitexact", "-flags:v", "+bitexact", "-flags:a", "+bitexact",
        "-movflags", "+faststart", str(out),
    ]


def render(
    spec: EditSpec,
    assets: dict[str, RenderAsset],
    out: Path,
    mode: Mode = "final",
    music: str | None = None,
    timeout: int = 1500,
) -> MediaInfo:
    """Render the spec to `out` and return what ffprobe says about the result."""
    with tempfile.TemporaryDirectory(prefix="reel_render_") as tmp:
        cmd = build_command(spec, assets, out, Path(tmp), mode, music)
        try:
            subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=timeout)
        except subprocess.CalledProcessError as exc:
            tail = " | ".join((exc.stderr or "").strip().splitlines()[-4:])
            raise RenderError(f"FFmpeg failed: {tail[-600:] or exc.returncode}") from None
        except subprocess.TimeoutExpired:
            raise RenderError(f"the render took longer than {timeout} s") from None
    return probe_video(str(out))


def local_asset(asset_id: str, path: str) -> RenderAsset:
    """Probe a local file into a RenderAsset (used by the CLI and tests)."""
    if Path(path).suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
        from PIL import Image

        with Image.open(path) as im:
            info = AssetInfo(id=asset_id, kind="image", width=im.width, height=im.height)
    else:
        m = probe_video(path)
        info = AssetInfo(id=asset_id, kind="video", width=m.width, height=m.height, duration=m.duration,
                         has_audio=m.has_audio, fps=m.fps, hdr=m.hdr)
    return RenderAsset(src=path, info=info)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Render an edit spec with FFmpeg.")
    ap.add_argument("spec", help="edit spec JSON file")
    ap.add_argument("--asset", action="append", default=[], metavar="ID=PATH", help="repeat for every asset")
    ap.add_argument("-o", "--out", required=True)
    ap.add_argument("--preview", action="store_true", help="540x960 preview with a PREVIEW mark")
    ap.add_argument("--music", help="track mixed into a preview when audio.mode is instagram_audio")
    ap.add_argument("--print-command", action="store_true", help="print the FFmpeg arguments and stop")
    args = ap.parse_args(argv)

    spec = EditSpec.model_validate_json(Path(args.spec).read_text())
    assets = dict(pair.split("=", 1) for pair in args.asset)
    render_assets = {aid: local_asset(aid, path) for aid, path in assets.items()}
    errors = validate_spec(spec, {aid: a.info for aid, a in render_assets.items()})
    errors = [e for e in errors if "favourite" not in e and "beat" not in e]
    if errors:
        print("\n".join(f"invalid spec: {e}" for e in errors), file=sys.stderr)
        return 2
    mode: Mode = "preview" if args.preview else "final"
    if args.print_command:
        with tempfile.TemporaryDirectory() as tmp:
            print("\n".join(build_command(spec, render_assets, Path(args.out), Path(tmp), mode, args.music)))
        return 0
    info = render(spec, render_assets, Path(args.out), mode, args.music)
    print(f"wrote {args.out}: {info.width}x{info.height}, {info.duration:.2f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
