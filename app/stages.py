"""Pipeline stages. Each is a plain function with typed inputs and outputs that touches
storage but never the database, so it can run in a worker container and be tested alone."""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel

from .instagram import Instagram, InstagramError
from .planner import Planner, PlanError, PlanRequest
from .render import beats as beats_mod
from .render.build import RenderAsset, RenderError, render
from .render.probe import ProbeError, extract_keyframes, prepare_image, probe_video
from .spec import AssetInfo, EditSpec
from .storage import Storage

log = logging.getLogger(__name__)


class StageError(Exception):
    """A failure with a message that is safe and useful to show the owner."""


# --- analyse -------------------------------------------------------------
class SourceAsset(BaseModel):
    id: int
    kind: Literal["video", "image"]
    key: str
    name: str | None = None


class AnalysedAsset(BaseModel):
    id: int
    key: str  # photos get a new upright JPEG key
    info: AssetInfo
    keyframes: list[dict[str, Any]]


def analyse(job_id: int, assets: list[SourceAsset], storage: Storage) -> list[AnalysedAsset]:
    """Probe every file and make the small frames the planner looks at."""
    out: list[AnalysedAsset] = []
    with tempfile.TemporaryDirectory(prefix="reel_analyse_") as tmp:
        work = Path(tmp)
        for asset in assets:
            label = asset.name or asset.key.rsplit("/", 1)[-1]
            spec_id = f"a{asset.id}"
            try:
                if asset.kind == "video":
                    src = storage.read_url(asset.key)
                    media = probe_video(src)
                    frames = []
                    for t, path in extract_keyframes(src, media, work, spec_id):
                        key = f"jobs/{job_id}/keyframes/{path.name}"
                        storage.upload_file(path, key, "image/jpeg")
                        frames.append({"t": t, "key": key})
                    info = AssetInfo(id=spec_id, kind="video", width=media.width, height=media.height,
                                     duration=media.duration, has_audio=media.has_audio, fps=media.fps, hdr=media.hdr)
                    out.append(AnalysedAsset(id=asset.id, key=asset.key, info=info, keyframes=frames))
                else:
                    original = work / f"{spec_id}_original"
                    upright, small = work / f"{spec_id}_upright.jpg", work / f"{spec_id}_small.jpg"
                    storage.download_file(asset.key, original)
                    media = prepare_image(original, upright, small)
                    upright_key = asset.key if asset.key.endswith("_upright.jpg") else f"{asset.key.rsplit('.', 1)[0]}_upright.jpg"
                    small_key = f"jobs/{job_id}/keyframes/{spec_id}.jpg"
                    storage.upload_file(upright, upright_key, "image/jpeg")
                    storage.upload_file(small, small_key, "image/jpeg")
                    info = AssetInfo(id=spec_id, kind="image", width=media.width, height=media.height)
                    out.append(AnalysedAsset(id=asset.id, key=upright_key, info=info, keyframes=[{"t": None, "key": small_key}]))
            except ProbeError as exc:
                raise StageError(f"could not read {label}: {exc}") from None
    return out


# --- plan ----------------------------------------------------------------
def plan(request: PlanRequest, storage: Storage, client: Any | None = None, model: str | None = None) -> EditSpec:
    model = model or os.environ.get("PLANNER_MODEL")
    if not model:
        raise StageError("PLANNER_MODEL is not set")
    if client is None:
        import anthropic

        client = anthropic.Anthropic()
    try:
        return Planner(client, model, storage.read_bytes).plan(request)
    except PlanError as exc:
        raise StageError(str(exc)) from None
    except Exception as exc:  # SDK errors: report the type and status, never request contents
        status = getattr(exc, "status_code", None)
        raise StageError(f"the planner call failed ({type(exc).__name__}{f', HTTP {status}' if status else ''})") from None


# --- render --------------------------------------------------------------
class RenderRequest(BaseModel):
    job_id: int
    spec: EditSpec
    assets: list[AnalysedAsset]
    mode: Literal["preview", "final"]
    music_key: str | None = None


class RenderResult(BaseModel):
    key: str
    size: int
    duration: float
    width: int
    height: int
    compliance: str | None = None


def compliance_check(path: Path) -> str | None:
    """ffmpeg-skill's Reels delivery check, when it is installed. Advisory only."""
    root = beats_mod.skill_dir()
    if root is None:
        return None
    try:
        proc = subprocess.run([sys.executable, str(root / "scripts" / "check.py"), str(path), "--platform", "reels"],
                              capture_output=True, text=True, timeout=180)
    except subprocess.SubprocessError:
        return None
    lines = (proc.stderr or proc.stdout or "").strip().splitlines()
    return "ok" if proc.returncode == 0 else (lines[-1][:300] if lines else "failed")


def render_stage(req: RenderRequest, storage: Storage) -> RenderResult:
    assets = {a.info.id: RenderAsset(src=storage.read_url(a.key), info=a.info) for a in req.assets}
    key = f"jobs/{req.job_id}/renders/v{req.spec.version}_{req.mode}.mp4"
    with tempfile.TemporaryDirectory(prefix="reel_stage_") as tmp:
        out = Path(tmp) / "out.mp4"
        music = None
        if req.mode == "preview" and req.music_key and storage.size(req.music_key):
            music_path = Path(tmp) / "music"
            storage.download_file(req.music_key, music_path)
            music = str(music_path)
        try:
            media = render(req.spec, assets, out, req.mode, music)
        except (RenderError, ProbeError) as exc:
            raise StageError(str(exc)) from None
        compliance = compliance_check(out) if req.mode == "final" else None
        if compliance and compliance != "ok":
            log.warning("job %s: Reels compliance check: %s", req.job_id, compliance)
        storage.upload_file(out, key, "video/mp4")
        return RenderResult(key=key, size=out.stat().st_size, duration=media.duration or 0, width=media.width,
                            height=media.height, compliance=compliance)


# --- beats for a favourite audio --------------------------------------------
class BeatsRequest(BaseModel):
    favourite_id: int
    audio_id: str
    download_url: str


def audio_preview_key(audio_id: str) -> str:
    return f"audio/{audio_id}.preview"


def beats_stage(req: BeatsRequest, storage: Storage, http: httpx.Client | None = None) -> dict[str, Any]:
    """Download the track's preview once, keep it for previews, and measure its beats from zero."""
    client = http or httpx.Client(timeout=60, follow_redirects=True)
    with tempfile.TemporaryDirectory(prefix="reel_beats_") as tmp:
        path = Path(tmp) / "preview"
        try:
            resp = client.get(req.download_url)
        except httpx.HTTPError as exc:
            raise StageError(f"could not download the audio preview ({type(exc).__name__})") from None
        if resp.status_code != 200 or not resp.content:
            raise StageError(f"the audio preview link did not work (HTTP {resp.status_code})")
        path.write_bytes(resp.content)
        storage.upload_file(path, audio_preview_key(req.audio_id))
        grid = beats_mod.detect_beats(path)
    if grid is None:
        return {"favourite_id": req.favourite_id, "tempo": None, "beats": None}
    return {"favourite_id": req.favourite_id, "tempo": grid.tempo, "beats": grid.beats, "method": grid.method}


# --- publish ---------------------------------------------------------------
class PublishRequest(BaseModel):
    job_id: int
    kind: Literal["reel", "story"]
    key: str
    caption: str = ""
    audio: dict[str, Any] | None = None  # {"audio_id", "audio_volume", "video_volume"}
    token: str
    ig_user_id: str
    api_version: str


def publish_stage(req: PublishRequest, storage: Storage, client: Instagram | None = None,
                  sleep: Callable[[float], None] | None = None) -> dict[str, Any]:
    """Rate-limit check, container, wait, publish, permalink. Never retried automatically."""
    ig = client or Instagram(req.token, req.ig_user_id, req.api_version)
    called_publish = False
    try:
        used, total = ig.publishing_limit()
        if total is not None and used >= total:
            raise StageError(f"Instagram's publishing limit is reached ({used} of {total} posts in 24 hours). Try later.")
        url = storage.presigned_get(req.key, 3600)
        if req.kind == "reel":
            container = ig.create_reel_container(url, req.caption, req.audio)
        else:
            container = ig.create_story_container(url)
        ig.wait_for_container(container, **({"sleep": sleep} if sleep else {}))
        called_publish = True
        media_id = ig.publish(container)
    except InstagramError as exc:
        warning = " It may still have been posted: check Instagram before trying again." if called_publish else ""
        raise StageError(exc.plain() + warning) from None
    try:
        link = ig.permalink(media_id)
    except InstagramError:
        link = None  # published; only the link lookup failed
    return {"media_id": media_id, "permalink": link, "kind": req.kind}


# --- dispatch ----------------------------------------------------------------
def execute(stage: str, payload: dict[str, Any], storage: Storage) -> dict[str, Any]:
    """Run one stage from a JSON payload and return a JSON result."""
    if stage == "analyse":
        assets = [SourceAsset.model_validate(a) for a in payload["assets"]]
        return {"assets": [a.model_dump() for a in analyse(payload["job_id"], assets, storage)]}
    if stage == "plan":
        return {"spec": plan(PlanRequest.model_validate(payload), storage).model_dump()}
    if stage == "render":
        return render_stage(RenderRequest.model_validate(payload), storage).model_dump()
    if stage == "beats":
        return beats_stage(BeatsRequest.model_validate(payload), storage)
    if stage == "publish":
        return publish_stage(PublishRequest.model_validate(payload), storage)
    raise StageError(f"unknown stage {stage!r}")


def run(stage: str, payload: dict[str, Any], storage: Storage) -> dict[str, Any]:
    """Execute and wrap the outcome as the event the orchestrator consumes."""
    try:
        return {"ok": True, "result": execute(stage, payload, storage)}
    except StageError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:
        log.exception("stage %s crashed", stage)
        return {"ok": False, "error": f"unexpected {type(exc).__name__}"}
