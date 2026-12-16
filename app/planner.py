"""Planner: builds the prompt from media descriptions and the brief, calls Claude,
and validates the returned edit spec. It never touches media files, only small
keyframe images and metadata."""
from __future__ import annotations

import base64
import json
import logging
from collections.abc import Callable
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from .render.beats import BeatGrid
from .spec import (
    BEAT_TOLERANCE_S,
    CROSSFADE_S,
    DEFAULT_LENGTH_S,
    MAX_TOTAL_S,
    MIN_SEGMENT_S,
    AssetInfo,
    EditSpec,
    nearest_beat_error,
    validate_spec,
)

log = logging.getLogger(__name__)

MAX_IMAGES = 60
MAX_TOKENS = 16000


class PlanError(Exception):
    pass


class Keyframe(BaseModel):
    t: float | None = None  # source time in seconds; None for a photo
    key: str


class FavouriteRef(BaseModel):
    id: int
    nickname: str
    title: str | None = None


class PlanRequest(BaseModel):
    version: int
    format: Literal["reel", "story"] = "reel"
    brief: str = ""
    assets: list[AssetInfo]
    keyframes: dict[str, list[Keyframe]] = {}
    favourite: FavouriteRef | None = None
    beats: BeatGrid | None = None
    previous_spec: dict[str, Any] | None = None
    revision_request: str | None = None


def _nullable(kind: str) -> dict[str, Any]:
    return {"type": [kind, "null"]}


def _object(properties: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


_FOCUS = _object({"x": {"type": "number"}, "y": {"type": "number"}})
# The shape Claude must return. Ranges and cross-field rules are enforced afterwards by spec.py.
WIRE_SCHEMA: dict[str, Any] = _object({
    "segments": {"type": "array", "items": _object({
        "asset_id": {"type": "string"},
        "type": {"type": "string", "enum": ["video", "image"]},
        "source_in": _nullable("number"),
        "source_out": _nullable("number"),
        "duration": _nullable("number"),
        "fit": {"type": "string", "enum": ["cover", "contain"]},
        "focus": _FOCUS,
        "keep_source_audio": {"type": "boolean"},
        "motion": {"type": "string", "enum": ["none", "zoom_in", "zoom_out"]},
        "transition_in": {"type": "string", "enum": ["cut", "crossfade"]},
    })},
    "captions": {"type": "array", "items": _object({
        "text": {"type": "string"},
        "start": {"type": "number"},
        "end": {"type": "number"},
        "position": {"type": "string", "enum": ["top", "middle", "bottom"]},
        "style": {"type": "string", "enum": ["title", "body"]},
    })},
    "audio": _object({
        "mode": {"type": "string", "enum": ["source", "instagram_audio", "silent"]},
        "favourite_id": _nullable("integer"),
        "audio_volume": {"type": "integer"},
        "video_volume": {"type": "integer"},
        "sync_to_beats": {"type": "boolean"},
    }),
    "notes": {"type": "string"},
    "post_caption": {"type": "string"},
})

SYSTEM = f"""You are the editor inside a tool that turns one person's own photos and video clips into a short \
vertical (9:16) Instagram Reel or Story. The owner does not use editing software. They send footage and a short \
brief in a chat, and they want a clean, confident edit back without having to think about technique. You never \
see or touch the media files. You see small still frames sampled from each clip, with the source time of each \
frame, plus metadata. You answer with an edit spec in JSON, and a separate renderer follows it exactly.

How the edit spec works
- segments play in order. A video segment uses the part of its clip from source_in to source_out, in seconds of \
that clip; set duration to null. An image segment shows a photo for duration seconds; set source_in and \
source_out to null. Every segment must last at least {MIN_SEGMENT_S} seconds and stay inside its clip.
- The output frame is 1080x1920. fit "cover" scales the picture to fill the frame and crops the rest; focus is \
the point of the source picture (x and y as fractions from the top-left) that must stay in frame, so put it on \
the subject. Most footage is landscape, and cover keeps only about a third of its width, so the focus point \
decides whether the subject is in the shot at all. fit "contain" shows the whole picture over a blurred copy of \
itself; use it when cropping would lose what matters, such as a wide scenic view or a group.
- motion applies to photos only: "zoom_in" or "zoom_out" is a slow push that stops a still feeling frozen. Use \
"none" for video.
- transition_in is how a segment arrives: "cut", or "crossfade" ({CROSSFADE_S} seconds, centred on the join). \
Cuts are the default and feel energetic. A crossfade suits a change of place or mood; a few is plenty.
- captions are text drawn on the video between start and end, in seconds of the finished edit. Style "title" is \
large, "body" is smaller. Keep them short, plain text without emoji (the font has none), and few: one opening \
title is usually enough unless the brief asks for more. Do not narrate what the viewer can already see.
- audio.mode: "instagram_audio" when a saved Instagram track is given below (set favourite_id to its id; the \
track is attached when the Reel is published and always plays from its start); "source" when the clips' own \
sound should carry the video; "silent" when the owner will add music in the Instagram app. audio_volume and \
video_volume (0 to 100) are the levels of the track and of the clips' own sound. keep_source_audio decides, per \
video segment, whether that clip's sound is kept in the file. Action footage usually has wind and handling \
noise, so under a music track keep it off unless a moment's sound is the point (a cheer, a landing), and if you \
keep it give video_volume a modest value.
- notes: one or two plain sentences for the owner on what you built and why. post_caption: a short suggested \
caption for the Instagram post itself, in the owner's voice, without hashtag spam.

What makes the edit good
- Open on the strongest moment; the first second decides whether people keep watching. End on something that \
feels like an ending.
- Use the best few seconds of each clip, not the first few. Use the frame times to find where the action is, \
and leave out clips that are weak, blurry or repetitive unless the brief says to use everything.
- Vary shot length. Action reads well at 1 to 2.5 seconds a shot; a scenic or emotional shot can hold longer.
- Follow the brief where it is specific. Where it is silent, make the choices a good editor would.
- Length: when the brief gives none, aim for {DEFAULT_LENGTH_S['reel'][0]:.0f} to {DEFAULT_LENGTH_S['reel'][1]:.0f} \
seconds for a reel and at most {DEFAULT_LENGTH_S['story'][1]:.0f} seconds for a story. Hard limits are \
{MAX_TOTAL_S['reel']:.0f} seconds for a reel and {MAX_TOTAL_S['story']:.0f} for a story. With little footage, \
make a shorter edit and do not pad it.

Cutting to the beat
When beat times are given, set audio.sync_to_beats to true and make every join between segments land on a beat. \
The first segment starts at 0, so each segment's length is the gap between two of the listed beat times. Cutting \
every second or fourth beat usually feels better than every beat. The tool rejects a join more than \
{BEAT_TOLERANCE_S * 1000:.0f} ms from a beat. When no beat times are given, set sync_to_beats to false."""


def _sample(frames: list[Keyframe], limit: int) -> list[Keyframe]:
    if len(frames) <= limit:
        return frames
    step = len(frames) / limit
    return [frames[int(step * (i + 0.5))] for i in range(limit)]


def _describe(asset: AssetInfo) -> str:
    if asset.kind == "image":
        return f"Asset {asset.id}: photo, {asset.width}x{asset.height}."
    sound = "has sound" if asset.has_audio else "no sound"
    return f"Asset {asset.id}: video, {asset.width}x{asset.height}, {asset.duration or 0:.2f} s long, {sound}."


class Planner:
    def __init__(self, client: Any, model: str, load_image: Callable[[str], bytes]) -> None:
        self.client = client
        self.model = model
        self.load_image = load_image

    # --- prompt ---------------------------------------------------------
    def build_messages(self, req: PlanRequest) -> list[dict[str, Any]]:
        content: list[dict[str, Any]] = []
        per_asset = max(2, min(20, MAX_IMAGES // max(len(req.assets), 1)))
        for asset in req.assets:
            content.append({"type": "text", "text": _describe(asset)})
            for frame in _sample(req.keyframes.get(asset.id, []), per_asset):
                if frame.t is not None:
                    content.append({"type": "text", "text": f"{asset.id} at {frame.t:.1f} s:"})
                data = base64.standard_b64encode(self.load_image(frame.key)).decode()
                content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": data}})
        # The media section is identical across revisions of one job, so cache up to here.
        content[-1]["cache_control"] = {"type": "ephemeral"}

        lines = [f"Format: {req.format}.", f"Brief from the owner: {req.brief.strip() or '(none given)'}"]
        if req.favourite:
            title = f' ("{req.favourite.title}")' if req.favourite.title else ""
            lines.append(f'Instagram track chosen: favourite id {req.favourite.id}, saved as "{req.favourite.nickname}"{title}.')
            if req.beats:
                beats = ", ".join(f"{b:.2f}" for b in req.beats.beats if b <= MAX_TOTAL_S[req.format])
                lines.append(f"The track is about {req.beats.tempo:.0f} BPM. Beat times in seconds from its start: {beats}")
            else:
                lines.append("No beat times are available for this track, so do not sync to beats.")
        else:
            lines.append("No Instagram track is chosen, so audio.mode must be source or silent.")
        if req.previous_spec is not None:
            lines.append("The current edit spec is:\n" + json.dumps(req.previous_spec, indent=1))
            lines.append(f"The owner watched the preview and asked for this change: {req.revision_request}")
            lines.append("Return a complete new edit spec. Change what they asked for and keep the rest as it is.")
        else:
            lines.append("Return the edit spec.")
        content.append({"type": "text", "text": "\n\n".join(lines)})
        return [{"role": "user", "content": content}]

    # --- model call -----------------------------------------------------
    def _call(self, messages: list[dict[str, Any]]) -> str:
        response = self.client.messages.create(
            model=self.model,
            max_tokens=MAX_TOKENS,
            system=SYSTEM,
            messages=messages,
            output_config={"format": {"type": "json_schema", "schema": WIRE_SCHEMA}},
        )
        if response.stop_reason == "refusal":
            raise PlanError("the planner model declined this request")
        if response.stop_reason == "max_tokens":
            raise PlanError("the planner's answer was cut off")
        text = next((b.text for b in response.content if b.type == "text"), None)
        if not text:
            raise PlanError("the planner returned no edit spec")
        return text

    def _check(self, text: str, req: PlanRequest) -> tuple[EditSpec | None, list[str]]:
        try:
            raw = json.loads(text)
            if not isinstance(raw, dict):
                return None, ["the answer is not a JSON object"]
            raw.update(version=req.version, format=req.format)
            raw.pop("canvas", None)
            spec = EditSpec.model_validate(raw)
        except ValueError as exc:
            if isinstance(exc, ValidationError):
                return None, [f'{".".join(str(p) for p in e["loc"])}: {e["msg"]}' for e in exc.errors()]
            return None, [f"the answer is not valid JSON: {exc}"]
        assets = {a.id: a for a in req.assets}
        beats = req.beats.beats if req.beats else None
        if spec.audio.sync_to_beats and beats:
            snap_to_beats(spec, assets, beats)
        favourites = {req.favourite.id} if req.favourite else set()
        return spec, validate_spec(spec, assets, beats=beats, favourite_ids=favourites)

    def plan(self, req: PlanRequest) -> EditSpec:
        """One call, and exactly one repair attempt if the answer fails validation."""
        messages = self.build_messages(req)
        text = self._call(messages)
        spec, errors = self._check(text, req)
        if not errors and spec is not None:
            return spec
        log.info("planner output failed validation (%d problems); asking for one repair", len(errors))
        messages += [
            {"role": "assistant", "content": text},
            {"role": "user", "content": "That edit spec was rejected for these reasons:\n- " + "\n- ".join(errors)
             + "\n\nReturn a complete corrected edit spec."},
        ]
        spec, errors = self._check(self._call(messages), req)
        if errors or spec is None:
            raise PlanError("the edit plan was invalid after one repair attempt: " + "; ".join(errors[:4]))
        return spec


def snap_to_beats(spec: EditSpec, assets: dict[str, AssetInfo], beats: list[float], reach: float = 0.25) -> None:
    """Nudge joins that are close to a beat exactly onto it, so small arithmetic slips
    by the planner do not cost a repair round. Larger misses are left for validation."""
    start = 0.0
    for seg in spec.segments[:-1]:
        end = start + seg.length
        target = min(beats, key=lambda b: abs(b - end))
        length = target - start
        if nearest_beat_error(end, beats) <= reach and length >= MIN_SEGMENT_S and abs(target - end) > 1e-6:
            if seg.type == "image":
                seg.duration = round(length, 4)
            else:
                clip = assets[seg.asset_id].duration if seg.asset_id in assets else None
                new_in = float(seg.source_in)  # type: ignore[arg-type]
                if clip is not None and new_in + length > clip:
                    new_in = clip - length
                if new_in >= 0:
                    seg.source_in, seg.source_out = round(new_in, 4), round(new_in + length, 4)
        start += seg.length
