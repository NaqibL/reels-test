"""The edit spec: the only thing that passes between the planner and the renderer."""
from __future__ import annotations

import re
from bisect import bisect_left
from typing import Literal

from pydantic import BaseModel, Field, model_validator

CROSSFADE_S = 0.3
BEAT_TOLERANCE_S = 0.040
MIN_SEGMENT_S = 0.4
# Publishing limits. Meta's docs were not reachable when this was written; confirm
# against the Content Publishing page (Reels 3 s to 15 min, Stories up to 60 s).
MIN_TOTAL_S = 3.0
MAX_TOTAL_S = {"reel": 180.0, "story": 60.0}
DEFAULT_LENGTH_S = {"reel": (12.0, 20.0), "story": (3.0, 10.0)}

_NON_BMP = re.compile(r"[^\u0000-￿]|[☀-➿️‍]")


class Canvas(BaseModel):
    width: Literal[1080] = 1080
    height: Literal[1920] = 1920
    fps: Literal[30] = 30


class Focus(BaseModel):
    x: float = Field(default=0.5, ge=0, le=1)
    y: float = Field(default=0.5, ge=0, le=1)


class Segment(BaseModel):
    asset_id: str
    type: Literal["video", "image"]
    source_in: float | None = Field(default=None, ge=0)
    source_out: float | None = Field(default=None, gt=0)
    duration: float | None = Field(default=None, gt=0)
    fit: Literal["cover", "contain"] = "cover"
    focus: Focus = Focus()
    keep_source_audio: bool = False
    motion: Literal["none", "zoom_in", "zoom_out"] = "none"
    transition_in: Literal["cut", "crossfade"] = "cut"

    @model_validator(mode="after")
    def _shape(self) -> "Segment":
        if self.type == "video":
            if self.source_in is None or self.source_out is None:
                raise ValueError("a video segment needs source_in and source_out")
            if self.source_out <= self.source_in:
                raise ValueError("source_out must be after source_in")
            self.duration = None
            self.motion = "none"
        else:
            if self.duration is None:
                raise ValueError("an image segment needs duration")
            self.source_in = self.source_out = None
            self.keep_source_audio = False
        return self

    @property
    def length(self) -> float:
        if self.type == "video":
            return float(self.source_out) - float(self.source_in)  # type: ignore[arg-type]
        return float(self.duration)  # type: ignore[arg-type]


class Caption(BaseModel):
    text: str = Field(min_length=1, max_length=120)
    start: float = Field(ge=0)
    end: float = Field(gt=0)
    position: Literal["top", "middle", "bottom"] = "bottom"
    style: Literal["title", "body"] = "body"

    @model_validator(mode="after")
    def _clean(self) -> "Caption":
        if self.end <= self.start:
            raise ValueError("caption end must be after start")
        # The bundled font has no emoji; drop them rather than draw empty boxes.
        self.text = " ".join(_NON_BMP.sub("", self.text).split()) or "-"
        return self


class Audio(BaseModel):
    mode: Literal["source", "instagram_audio", "silent"] = "silent"
    favourite_id: int | None = None
    audio_volume: int = Field(default=100, ge=0, le=100)
    video_volume: int = Field(default=0, ge=0, le=100)
    sync_to_beats: bool = False


class EditSpec(BaseModel):
    version: int = Field(ge=1)
    format: Literal["reel", "story"] = "reel"
    canvas: Canvas = Canvas()
    segments: list[Segment] = Field(min_length=1, max_length=60)
    captions: list[Caption] = Field(default_factory=list, max_length=20)
    audio: Audio = Audio()
    notes: str = ""
    # Suggested text for the Instagram post itself (not drawn on the video).
    post_caption: str = Field(default="", max_length=2200)

    @model_validator(mode="after")
    def _first_cut(self) -> "EditSpec":
        self.segments[0].transition_in = "cut"
        return self

    def boundaries(self) -> list[float]:
        """Timeline time where each segment starts, plus the end. Crossfades are
        centred on the boundary, so the total is the plain sum of segment lengths."""
        out = [0.0]
        for seg in self.segments:
            out.append(out[-1] + seg.length)
        return out

    @property
    def total_duration(self) -> float:
        return self.boundaries()[-1]


class AssetInfo(BaseModel):
    """What analysis learned about one source file. `id` is what specs refer to."""
    id: str
    kind: Literal["video", "image"]
    width: int
    height: int
    duration: float | None = None
    has_audio: bool = False
    fps: float | None = None
    hdr: bool = False


def nearest_beat_error(t: float, beats: list[float]) -> float:
    i = bisect_left(beats, t)
    return min(abs(t - b) for b in beats[max(i - 1, 0): i + 1])


def validate_spec(
    spec: EditSpec,
    assets: dict[str, AssetInfo],
    *,
    beats: list[float] | None = None,
    favourite_ids: set[int] | None = None,
) -> list[str]:
    """Checks the schema cannot express. Returns human-readable problems; empty means valid."""
    errors: list[str] = []
    for i, seg in enumerate(spec.segments):
        where = f"segments[{i}]"
        asset = assets.get(seg.asset_id)
        if asset is None:
            errors.append(f"{where}: asset_id {seg.asset_id!r} does not exist (valid: {', '.join(sorted(assets))})")
            continue
        if asset.kind != seg.type:
            errors.append(f"{where}: {seg.asset_id} is a {asset.kind}, not a {seg.type}")
            continue
        if seg.type == "video" and asset.duration is not None and seg.source_out > asset.duration + 0.05:
            errors.append(
                f"{where}: source_out {seg.source_out:.2f} is past the end of {seg.asset_id} ({asset.duration:.2f} s)"
            )
        if seg.keep_source_audio and not asset.has_audio:
            errors.append(f"{where}: keep_source_audio is true but {seg.asset_id} has no audio")
        if seg.length < MIN_SEGMENT_S:
            errors.append(f"{where}: lasts {seg.length:.2f} s; the minimum is {MIN_SEGMENT_S} s")

    total = spec.total_duration
    if total < MIN_TOTAL_S:
        errors.append(f"total length {total:.1f} s is under the {MIN_TOTAL_S:.0f} s minimum")
    if total > MAX_TOTAL_S[spec.format]:
        errors.append(f"total length {total:.1f} s is over the {MAX_TOTAL_S[spec.format]:.0f} s limit for a {spec.format}")
    for i, cap in enumerate(spec.captions):
        if cap.end > total + 0.05:
            errors.append(f"captions[{i}]: ends at {cap.end:.2f} s, after the video ends ({total:.2f} s)")

    if spec.audio.mode == "instagram_audio":
        if spec.format == "story":
            errors.append("audio.mode instagram_audio is not possible for a story; use source or silent")
        if spec.audio.favourite_id is None:
            errors.append("audio.mode is instagram_audio but favourite_id is missing")
        elif favourite_ids is not None and spec.audio.favourite_id not in favourite_ids:
            errors.append(f"audio.favourite_id {spec.audio.favourite_id} is not a saved favourite")
    elif spec.audio.favourite_id is not None:
        errors.append("audio.favourite_id is only allowed when audio.mode is instagram_audio")

    if spec.audio.sync_to_beats:
        if not beats:
            errors.append("audio.sync_to_beats is true but no beat times are available; set it to false")
        else:
            for i, t in enumerate(spec.boundaries()[1:-1], start=1):
                err = nearest_beat_error(t, beats)
                if err > BEAT_TOLERANCE_S:
                    errors.append(
                        f"segments[{i}] starts at {t:.3f} s, {err * 1000:.0f} ms from the nearest beat "
                        f"(limit {BEAT_TOLERANCE_S * 1000:.0f} ms)"
                    )
    return errors
