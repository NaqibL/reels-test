"""Job state machine and pipeline. Decides which stage runs next and records every transition."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import tempfile
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

from .config import Settings
from .db import Database
from .instagram import Instagram, InstagramError, exchange_token
from .planner import FavouriteRef, Keyframe, PlanRequest
from .render.beats import BeatGrid
from .spec import AssetInfo, EditSpec
from .stages import audio_preview_key
from .storage import Storage
from .telegram import Telegram, TelegramError

log = logging.getLogger(__name__)

OPEN_JOB_KEY = "open_job_id"


class JobState(StrEnum):
    COLLECTING = "collecting"
    ANALYSING = "analysing"
    PLANNING = "planning"
    RENDERING_PREVIEW = "rendering_preview"
    AWAITING_REVIEW = "awaiting_review"
    RENDERING_FINAL = "rendering_final"
    AWAITING_DELIVERY = "awaiting_delivery"
    PUBLISHING = "publishing"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


S = JobState
TERMINAL = {S.DONE, S.CANCELLED}
FORWARD: dict[JobState, set[JobState]] = {
    S.COLLECTING: {S.ANALYSING},
    S.ANALYSING: {S.PLANNING},
    S.PLANNING: {S.RENDERING_PREVIEW},
    S.RENDERING_PREVIEW: {S.AWAITING_REVIEW},
    # Revise goes back to planning; Approve goes on to the final render.
    S.AWAITING_REVIEW: {S.PLANNING, S.RENDERING_FINAL},
    S.RENDERING_FINAL: {S.AWAITING_DELIVERY},
    S.AWAITING_DELIVERY: {S.PUBLISHING, S.DONE},
    S.PUBLISHING: {S.DONE, S.AWAITING_DELIVERY},
    S.DONE: set(),
    S.CANCELLED: set(),
    # A failed job can retry the stage that failed.
    S.FAILED: {S.ANALYSING, S.PLANNING, S.RENDERING_PREVIEW, S.RENDERING_FINAL, S.AWAITING_DELIVERY},
}


class InvalidTransition(Exception):
    pass


def can_transition(current: JobState, new: JobState) -> bool:
    if current in TERMINAL:
        return False
    if new in (S.FAILED, S.CANCELLED):
        return True
    return new in FORWARD[current]


class Orchestrator:
    def __init__(self, db: Database) -> None:
        self.db = db

    def open_job(self) -> dict[str, Any] | None:
        """The job the owner is currently working on, if any."""
        raw = self.db.get_setting(OPEN_JOB_KEY)
        if raw is None:
            return None
        job = self.db.get_job(int(raw))
        if job is None or JobState(job["state"]) in TERMINAL:
            self.db.delete_setting(OPEN_JOB_KEY)
            return None
        return job

    def start_job(self, format: str = "reel") -> dict[str, Any]:
        job_id = self.db.create_job(S.COLLECTING, format)
        self.db.set_setting(OPEN_JOB_KEY, str(job_id))
        log.info("job %s: created in %s", job_id, S.COLLECTING)
        job = self.db.get_job(job_id)
        assert job is not None
        return job

    def transition(self, job_id: int, new: JobState, *, failed_stage: str | None = None, error: str | None = None) -> None:
        job = self.db.get_job(job_id)
        if job is None:
            raise InvalidTransition(f"job {job_id} does not exist")
        current = JobState(job["state"])
        if not can_transition(current, new):
            raise InvalidTransition(f"job {job_id}: {current} -> {new} is not allowed")
        if new is S.FAILED:
            self.db.update_job(job_id, state=new, failed_stage=failed_stage or current, error=error)
        else:
            self.db.update_job(job_id, state=new, failed_stage=None, error=None)
        log.info("job %s: %s -> %s", job_id, current, new)
        if new in TERMINAL and self.db.get_setting(OPEN_JOB_KEY) == str(job_id):
            self.db.delete_setting(OPEN_JOB_KEY)

    def add_to_brief(self, job_id: int, text: str) -> None:
        job = self.db.get_job(job_id)
        assert job is not None
        brief = f'{job["brief"]}\n{text}'.strip()
        self.db.update_job(job_id, brief=brief)


# ---------------------------------------------------------------------------
# Pipeline: moves one job through its stages and talks to the owner about it.
# ---------------------------------------------------------------------------

STAGE_OF_STATE = {
    S.ANALYSING: "analyse", S.PLANNING: "plan", S.RENDERING_PREVIEW: "render",
    S.RENDERING_FINAL: "render", S.PUBLISHING: "publish",
}
STAGE_LABEL = {
    S.ANALYSING: "Reading your files", S.PLANNING: "Planning the edit",
    S.RENDERING_PREVIEW: "Rendering the preview", S.RENDERING_FINAL: "Rendering the final file",
    S.PUBLISHING: "Publishing",
}
TELEGRAM_SEND_LIMIT = 49 * 1024 * 1024  # bots can send files up to 50 MB
TOKEN_REFRESH_WINDOW_S = 14 * 24 * 3600
CLEANUP_AFTER_DAYS = 7


class Workers(Protocol):
    async def spawn(self, stage: str, payload: dict[str, Any], ref: str, attempt: str) -> None: ...


def buttons(*rows: list[tuple[str, str]]) -> dict[str, Any]:
    return {"inline_keyboard": [[{"text": text, "callback_data": data} for text, data in row] for row in rows]}


class Pipeline:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        telegram: Telegram,
        storage: Storage,
        workers: Workers,
        instagram_factory: Callable[[str], Instagram] | None = None,
        token_exchange: Callable[[str], Any] | None = None,
    ) -> None:
        self.settings, self.db, self.tg, self.storage, self.workers = settings, db, telegram, storage, workers
        self.orch = Orchestrator(db)
        self._instagram_factory = instagram_factory or (
            lambda token: Instagram(token, settings.ig_user_id or "", settings.graph_api_version or "")
        )
        self._token_exchange = token_exchange or (
            lambda token: exchange_token(settings.meta_app_id or "", settings.meta_app_secret or "",
                                         settings.graph_api_version or "", token)
        )

    async def say(self, text: str, reply_markup: dict[str, Any] | None = None) -> None:
        await self.tg.send_message(self.settings.owner_telegram_id, text, reply_markup)

    # --- Instagram availability ------------------------------------------
    def instagram_ready(self) -> bool:
        return self.settings.instagram_configured and bool(self.db.get_setting("ig_token"))

    def instagram(self) -> Instagram:
        return self._instagram_factory(self.db.get_setting("ig_token") or "")

    # --- spawning and events ---------------------------------------------
    async def _spawn(self, ref: str, stage: str, payload: dict[str, Any]) -> None:
        attempt = secrets.token_hex(8)
        self.db.set_setting(f"attempt:{ref}", attempt)
        await self.workers.spawn(stage, payload, ref, attempt)

    async def _spawn_for_job(self, job_id: int, stage: str, payload: dict[str, Any]) -> None:
        try:
            await self._spawn(f"job:{job_id}", stage, payload)
        except Exception as exc:
            log.exception("job %s: could not start stage %s", job_id, stage)
            await self._fail(job_id, f"could not start the worker ({type(exc).__name__})")

    async def handle_event(self, event: dict[str, Any]) -> None:
        """A worker finished a stage. Stale events (cancelled or superseded work) are dropped."""
        ref, attempt = str(event.get("ref")), event.get("attempt")
        if self.db.get_setting(f"attempt:{ref}") != attempt:
            log.info("dropped stale event for %s (%s)", ref, event.get("stage"))
            return
        self.db.delete_setting(f"attempt:{ref}")
        kind, _, raw_id = ref.partition(":")
        if kind == "fav":
            await self._on_beats(int(raw_id), event)
            return
        job = self.db.get_job(int(raw_id))
        if job is None or STAGE_OF_STATE.get(JobState(job["state"])) != event.get("stage"):
            log.info("dropped event for %s: job is %s", ref, job and job["state"])
            return
        if not event.get("ok"):
            await self._fail(job["id"], str(event.get("error") or "unknown error"))
            return
        result = event.get("result") or {}
        state = JobState(job["state"])
        try:
            if state is S.ANALYSING:
                await self._on_analysed(job, result)
            elif state is S.PLANNING:
                await self._on_planned(job, result)
            elif state in (S.RENDERING_PREVIEW, S.RENDERING_FINAL):
                await self._on_rendered(job, result)
            elif state is S.PUBLISHING:
                await self._on_published(job, result)
        except TelegramError as exc:
            await self._fail(job["id"], f"could not send to Telegram ({exc.description})")

    async def _fail(self, job_id: int, error: str) -> None:
        job = self.db.get_job(job_id)
        if job is None:
            return
        state = JobState(job["state"])
        if state is S.PUBLISHING:
            # Never retried automatically: a second publish call could double-post.
            self.orch.transition(job_id, S.AWAITING_DELIVERY)
            await self.say(f"Publishing did not finish. {error}\nNothing was retried.")
            await self._send_delivery_prompt(job_id)
            return
        self.orch.transition(job_id, S.FAILED, failed_stage=state, error=error)
        await self.say(f"{STAGE_LABEL.get(state, state)} failed: {error}",
                       buttons([("Try again", f"retry:{job_id}"), ("Cancel", f"cancel:{job_id}")]))

    # --- stage: analyse -----------------------------------------------------
    async def start(self, job: dict[str, Any]) -> None:
        assets = self.db.list_assets(job["id"])
        if not assets:
            await self.say("Send at least one photo or clip first.")
            return
        self.orch.transition(job["id"], S.ANALYSING)
        await self.say(f"Looking through your {len(assets)} file(s). The preview usually takes a few minutes.")
        await self._spawn_analyse(job["id"])

    async def _spawn_analyse(self, job_id: int) -> None:
        payload = {"job_id": job_id, "assets": [
            {"id": a["id"], "kind": a["kind"], "key": a["r2_key"], "name": a["original_name"]}
            for a in self.db.list_assets(job_id)
        ]}
        await self._spawn_for_job(job_id, "analyse", payload)

    async def _on_analysed(self, job: dict[str, Any], result: dict[str, Any]) -> None:
        for item in result["assets"]:
            info = item["info"]
            self.db.update_asset(
                item["id"], r2_key=item["key"], duration=info.get("duration"), width=info["width"],
                height=info["height"], has_audio=int(bool(info.get("has_audio"))),
                keyframe_keys=json.dumps({"frames": item["keyframes"], "fps": info.get("fps"), "hdr": info.get("hdr", False)}),
            )
        self.orch.transition(job["id"], S.PLANNING)
        await self._spawn_plan(job["id"], None)

    def _analysed_assets(self, job_id: int) -> list[dict[str, Any]]:
        out = []
        for a in self.db.list_assets(job_id):
            extra = json.loads(a["keyframe_keys"] or "{}")
            extra = extra if isinstance(extra, dict) else {}
            info = AssetInfo(id=f'a{a["id"]}', kind=a["kind"], width=a["width"] or 0, height=a["height"] or 0,
                             duration=a["duration"], has_audio=bool(a["has_audio"]), fps=extra.get("fps"),
                             hdr=bool(extra.get("hdr")))
            out.append({"id": a["id"], "key": a["r2_key"], "info": info.model_dump(), "keyframes": extra.get("frames", [])})
        return out

    # --- stage: plan --------------------------------------------------------
    def _match_favourite(self, text: str) -> dict[str, Any] | None:
        found = [f for f in self.db.list_favourites()
                 if re.search(rf"(?<!\w){re.escape(f['nickname'])}(?!\w)", text, re.IGNORECASE)]
        return max(found, key=lambda f: len(f["nickname"])) if found else None

    async def _resolve_favourite(self, job: dict[str, Any], latest: dict[str, Any] | None,
                                 revision: str | None) -> tuple[FavouriteRef | None, BeatGrid | None]:
        favourite = self._match_favourite(revision or "") or self._match_favourite(job["brief"])
        if favourite is None and latest is not None:
            previous = json.loads(latest["spec_json"]).get("audio", {}).get("favourite_id")
            favourite = self.db.get_favourite(previous) if previous else None
        if favourite is None:
            return None, None
        nickname = favourite["nickname"]
        if self.instagram_ready():
            try:  # a saved audio can be withdrawn from Instagram at any time
                await asyncio.to_thread(self.instagram().get_audio, favourite["audio_id"], favourite["audio_type"])
            except InstagramError as exc:
                if exc.is_auth:
                    await self.say(exc.plain())
                else:
                    await self.say(f'Your saved audio "{nickname}" is no longer available on Instagram. Planning without it.')
                    return None, None
        ref = FavouriteRef(id=favourite["id"], nickname=nickname, title=favourite["title"])
        if not favourite["beat_times_json"]:
            await self.say(f'"{nickname}" has no beat data, so this edit will not be cut to its beat.')
            return ref, None
        beats = BeatGrid(tempo=favourite["tempo"] or 0, beats=json.loads(favourite["beat_times_json"]), method="stored")
        return ref, beats

    async def _spawn_plan(self, job_id: int, revision: str | None) -> None:
        job = self.db.get_job(job_id)
        assert job is not None
        latest = self.db.latest_spec(job_id)
        favourite, beats = await self._resolve_favourite(job, latest, revision)
        fmt = job["format"]
        if re.search(r"\bstor(y|ies)\b", f'{job["brief"]} {revision or ""}', re.IGNORECASE):
            fmt = "story"
        elif re.search(r"\breels?\b", revision or "", re.IGNORECASE):
            fmt = "reel"
        if fmt != job["format"]:
            self.db.update_job(job_id, format=fmt)
        if revision:
            self.db.set_setting(f"pending_revision:{job_id}", revision)
        else:
            self.db.delete_setting(f"pending_revision:{job_id}")
        analysed = self._analysed_assets(job_id)
        request = PlanRequest(
            version=(latest["version"] + 1) if latest else 1, format=fmt, brief=job["brief"],
            assets=[AssetInfo.model_validate(a["info"]) for a in analysed],
            keyframes={a["info"]["id"]: [Keyframe(t=f.get("t"), key=f["key"]) for f in a["keyframes"]] for a in analysed},
            favourite=favourite, beats=beats,
            previous_spec=json.loads(latest["spec_json"]) if revision and latest else None,
            revision_request=revision,
        )
        await self.say("Reworking the edit." if revision else "Planning the edit.")
        await self._spawn_for_job(job_id, "plan", request.model_dump())

    async def _on_planned(self, job: dict[str, Any], result: dict[str, Any]) -> None:
        spec = EditSpec.model_validate(result["spec"])
        revision = self.db.get_setting(f"pending_revision:{job['id']}")
        self.db.add_spec(job["id"], spec.version, spec.model_dump_json(), revision)
        self.db.delete_setting(f"pending_revision:{job['id']}")
        self.orch.transition(job["id"], S.RENDERING_PREVIEW)
        await self._spawn_render(job["id"], "preview")

    # --- stage: render ------------------------------------------------------
    def _spec(self, job_id: int) -> EditSpec:
        latest = self.db.latest_spec(job_id)
        assert latest is not None
        return EditSpec.model_validate_json(latest["spec_json"])

    def _favourite_of(self, spec: EditSpec) -> dict[str, Any] | None:
        if spec.audio.mode != "instagram_audio" or spec.audio.favourite_id is None:
            return None
        return self.db.get_favourite(spec.audio.favourite_id)

    async def _spawn_render(self, job_id: int, mode: str) -> None:
        spec = self._spec(job_id)
        favourite = self._favourite_of(spec)
        payload = {
            "job_id": job_id, "spec": spec.model_dump(), "assets": self._analysed_assets(job_id), "mode": mode,
            "music_key": audio_preview_key(favourite["audio_id"]) if favourite and mode == "preview" else None,
        }
        await self._spawn_for_job(job_id, "render", payload)

    async def _on_rendered(self, job: dict[str, Any], result: dict[str, Any]) -> None:
        job_id = job["id"]
        spec = self._spec(job_id)
        if JobState(job["state"]) is S.RENDERING_FINAL:
            self.db.set_json(f"final:{job_id}", {"key": result["key"], "size": result["size"], "version": spec.version})
            self.orch.transition(job_id, S.AWAITING_DELIVERY)
            await self._send_delivery_prompt(job_id)
            return
        self.orch.transition(job_id, S.AWAITING_REVIEW)
        lines = [f"Preview of edit #{job_id}, version {spec.version} ({result['duration']:.0f} s)."]
        if spec.notes:
            lines.append(spec.notes)
        favourite = self._favourite_of(spec)
        if favourite:
            lines.append(f'Audio: {favourite["title"] or favourite["nickname"]}. It is mixed into this preview only; '
                         "Instagram attaches the real track when the Reel is published.")
        elif spec.audio.mode == "silent":
            lines.append("No sound in the file: add music in the Instagram app.")
        lines.append("Approve it, or tell me what to change.")
        markup = buttons([("Approve", f"approve:{job_id}:{spec.version}"), ("Revise", f"revise:{job_id}")],
                         [("Cancel", f"cancel:{job_id}")])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "preview.mp4"
            await asyncio.to_thread(self.storage.download_file, result["key"], path)
            await self.tg.send_video(self.settings.owner_telegram_id, path, "\n\n".join(lines)[:1024], markup,
                                     width=result.get("width"), height=result.get("height"),
                                     duration=round(result.get("duration") or 0))

    # --- review ---------------------------------------------------------------
    async def revise(self, job: dict[str, Any], request: str) -> None:
        self.orch.transition(job["id"], S.PLANNING)
        await self._spawn_plan(job["id"], request)

    async def approve(self, job: dict[str, Any], version: int) -> str | None:
        latest = self.db.latest_spec(job["id"])
        if job["state"] != S.AWAITING_REVIEW or latest is None or latest["version"] != version:
            return "That preview is out of date."
        self.orch.transition(job["id"], S.RENDERING_FINAL)
        await self.say("Approved. Rendering the full-quality file.")
        await self._spawn_render(job["id"], "final")
        return None

    async def retry(self, job: dict[str, Any]) -> str | None:
        if job["state"] != S.FAILED or not job["failed_stage"]:
            return "There is nothing to retry."
        stage = JobState(job["failed_stage"])
        self.orch.transition(job["id"], stage)
        await self.say(f"Trying again: {STAGE_LABEL.get(stage, stage).lower()}.")
        if stage is S.ANALYSING:
            await self._spawn_analyse(job["id"])
        elif stage is S.PLANNING:
            await self._spawn_plan(job["id"], self.db.get_setting(f"pending_revision:{job['id']}"))
        else:
            await self._spawn_render(job["id"], "preview" if stage is S.RENDERING_PREVIEW else "final")
        return None

    # --- delivery ---------------------------------------------------------------
    def post_caption(self, job_id: int) -> str:
        override = self.db.get_setting(f"post_caption:{job_id}")
        return override if override is not None else self._spec(job_id).post_caption

    def set_post_caption(self, job_id: int, text: str) -> None:
        clear = text.strip().lower() in ("none", "no caption", "-")
        self.db.set_setting(f"post_caption:{job_id}", "" if clear else text.strip()[:2200])

    async def _send_delivery_prompt(self, job_id: int) -> None:
        rows = []
        if self.instagram_ready():
            rows.append([("Publish as Reel", f"pub:{job_id}:reel"), ("Publish as Story", f"pub:{job_id}:story")])
        rows.append([("Send me the file", f"file:{job_id}")])
        await self.say(f"Edit #{job_id} is ready in full quality. How do you want it?", buttons(*rows))

    async def send_file(self, job: dict[str, Any]) -> str | None:
        final = self.db.get_json(f"final:{job['id']}")
        if job["state"] != S.AWAITING_DELIVERY or not final:
            return "That file is not ready."
        name = f"edit_{job['id']}_v{final['version']}.mp4"
        if final["size"] > TELEGRAM_SEND_LIMIT:
            url = self.storage.presigned_get(final["key"], 24 * 3600)
            await self.say(f"The file is {final['size'] / 1e6:.0f} MB, too big for me to send in Telegram. "
                           f"Download it here (the link works for 24 hours):\n{url}")
        else:
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / name
                await asyncio.to_thread(self.storage.download_file, final["key"], path)
                await self.tg.send_document(self.settings.owner_telegram_id, path, name, "Full quality, ready to post.")
        self.orch.transition(job["id"], S.DONE)
        return None

    async def confirm_publish(self, job: dict[str, Any], kind: str) -> str | None:
        """First tap: show exactly what would be posted. Nothing is published here."""
        if job["state"] != S.AWAITING_DELIVERY:
            return "That edit is not waiting to be delivered."
        if not self.instagram_ready():
            return "Instagram is not connected."
        job_id = job["id"]
        spec = self._spec(job_id)
        favourite = self._favourite_of(spec)
        lines = [f"Publish edit #{job_id} to Instagram as a {'Reel' if kind == 'reel' else 'Story'}?"]
        if kind == "reel":
            lines.append(f"Caption: {self.post_caption(job_id) or '(none)'}")
            if favourite:
                artist = f" by {favourite['artist']}" if favourite["artist"] else ""
                lines.append(f"Audio: {favourite['title'] or favourite['nickname']}{artist}")
                lines.append(f"Mix: track {spec.audio.audio_volume}%, clip sound {spec.audio.video_volume}%")
                lines.append("The beat sync was judged on a stand-in preview. Check the first few posts by ear.")
            else:
                lines.append("Audio: none attached (the file's own sound)")
            lines.append("To change the caption, send the new text now, then tap Publish as Reel again.")
        else:
            lines.append("Stories cannot carry a caption or an attached Instagram track. It posts with the file's own sound.")
        final = self.db.get_json(f"final:{job_id}") or {}
        await self.say("\n".join(lines), buttons([("Publish now", f"confirm:{job_id}:{kind}:{final.get('version')}"),
                                                  ("Back", f"back:{job_id}")]))
        return None

    async def publish(self, job: dict[str, Any], kind: str, version: int) -> str | None:
        """Second tap, on that specific render: the only path that publishes."""
        final = self.db.get_json(f"final:{job['id']}")
        if job["state"] != S.AWAITING_DELIVERY or not final or final["version"] != version:
            return "That confirmation is out of date."
        if not self.instagram_ready():
            return "Instagram is not connected."
        spec = self._spec(job["id"])
        favourite = self._favourite_of(spec) if kind == "reel" else None
        payload = {
            "job_id": job["id"], "kind": kind, "key": final["key"],
            "caption": self.post_caption(job["id"]) if kind == "reel" else "",
            "audio": {"audio_id": favourite["audio_id"], "audio_volume": spec.audio.audio_volume,
                      "video_volume": spec.audio.video_volume} if favourite else None,
            "token": self.db.get_setting("ig_token"), "ig_user_id": self.settings.ig_user_id,
            "api_version": self.settings.graph_api_version,
        }
        self.orch.transition(job["id"], S.PUBLISHING)
        await self.say("Publishing to Instagram. This can take a few minutes.")
        await self._spawn_for_job(job["id"], "publish", payload)
        return None

    async def _on_published(self, job: dict[str, Any], result: dict[str, Any]) -> None:
        self.orch.transition(job["id"], S.DONE)
        link = result.get("permalink")
        await self.say(f"Published: {link}" if link else "Published. Instagram did not return a link.")

    # --- audio favourites -----------------------------------------------------------
    async def audio_search(self, query: str) -> None:
        if not self.instagram_ready():
            await self.say("Instagram is not connected yet, so I cannot search audio. SETUP.md has the steps.")
            return
        if not query:
            await self.say("Tell me what to search for, for example: /audio blinding lights")
            return
        try:
            matches = await asyncio.to_thread(self.instagram().search_audio, query)
        except InstagramError as exc:
            await self.say(exc.plain())
            return
        if not matches:
            await self.say(f'No audio found for "{query}". Instagram only offers some tracks to apps. '
                           "You can still make the edit without music and add the audio in the Instagram app.")
            return
        self.db.set_json("last_audio_search", [m.model_dump() for m in matches])
        lines = []
        for i, m in enumerate(matches, start=1):
            length = f" ({m.duration_ms // 60000}:{m.duration_ms // 1000 % 60:02d})" if m.duration_ms else ""
            label = f"{i}. {m.title or 'Untitled'}{' - ' + m.artist if m.artist else ''}{length}"
            preview = False
            if m.download_url:
                try:
                    await self.tg.send_audio_url(self.settings.owner_telegram_id, m.download_url, label)
                    preview = True
                except TelegramError:
                    pass
            lines.append(label + ("" if preview else "  [no preview]"))
        await self.say("\n".join(lines) + "\n\nSave one with /saveaudio <number> <nickname>, for example: /saveaudio 1 gym")

    async def save_audio(self, argument: str) -> None:
        match = re.fullmatch(r"(\d+)\s+([\w][\w \-]{0,29})", argument.strip())
        results = self.db.get_json("last_audio_search") or []
        if not match:
            await self.say("Use /saveaudio <number> <nickname>, for example: /saveaudio 1 gym")
            return
        index, nickname = int(match.group(1)), match.group(2).strip().lower()
        if not 1 <= index <= len(results):
            await self.say("Search first with /audio <name>, then use a number from that list.")
            return
        m = results[index - 1]
        favourite_id = self.db.add_favourite(nickname, m["audio_id"], m["audio_type"], m.get("title"), m.get("artist"))
        if not m.get("download_url"):
            await self.say(f'Saved as "{nickname}". Instagram gave no preview file for it, so edits using it '
                           "cannot be cut to the beat.")
            return
        await self.say(f'Saved as "{nickname}". Measuring its beat.')
        payload = {"favourite_id": favourite_id, "audio_id": m["audio_id"], "download_url": m["download_url"]}
        try:
            await self._spawn(f"fav:{favourite_id}", "beats", payload)
        except Exception:
            log.exception("could not start beat detection")
            await self.say(f'Could not measure the beat of "{nickname}". It is saved, without beat sync.')

    async def _on_beats(self, favourite_id: int, event: dict[str, Any]) -> None:
        favourite = self.db.get_favourite(favourite_id)
        if favourite is None:
            return
        result = event.get("result") or {}
        if event.get("ok") and result.get("beats"):
            self.db.set_favourite_beats(favourite_id, result.get("tempo"), json.dumps(result["beats"]))
            await self.say(f'"{favourite["nickname"]}" is ready: about {result.get("tempo") or 0:.0f} BPM. '
                           f'Say "use my {favourite["nickname"]} track" in a brief to cut to its beat.')
        else:
            reason = event.get("error") or "no steady beat was found"
            await self.say(f'"{favourite["nickname"]}" is saved, but it cannot be beat-synced ({reason}).')

    async def list_audios(self) -> None:
        favourites = self.db.list_favourites()
        if not favourites:
            await self.say("No saved audio yet. Search with /audio <name>.")
            return
        lines = []
        for f in favourites:
            sync = f"{f['tempo']:.0f} BPM" if f["beat_times_json"] and f["tempo"] else "no beat sync"
            lines.append(f"{f['nickname']}: {f['title'] or 'Untitled'}{' - ' + f['artist'] if f['artist'] else ''} ({sync})")
        await self.say("\n".join(lines))

    # --- Instagram token and housekeeping -------------------------------------------
    async def set_instagram_token(self, token: str) -> dict[str, Any]:
        """Store a token from Facebook Login, swapped for a long-lived one first."""
        if not self.settings.instagram_configured:
            raise InstagramError("the META_* and IG_USER_ID variables are not set in the Modal secret")
        info = await asyncio.to_thread(self._token_exchange, token)
        username = await asyncio.to_thread(self._instagram_factory(info.access_token).username)
        self.db.set_setting("ig_token", info.access_token)
        self.db.set_setting("ig_token_expires_at", str(info.expires_at or ""))
        until = (datetime.fromtimestamp(info.expires_at, timezone.utc).strftime("%d %b %Y")
                 if info.expires_at else "an unknown date")
        await self.say(f"Instagram connected as @{username}. The token is valid until {until} and renews itself.")
        return {"username": username, "expires_at": info.expires_at}

    async def refresh_token_if_needed(self, force: bool = False) -> str:
        token = self.db.get_setting("ig_token")
        if not token or not self.settings.instagram_configured:
            return "not configured"
        raw = self.db.get_setting("ig_token_expires_at")
        expires_at = float(raw) if raw else None
        if not force and expires_at is not None and expires_at - time.time() > TOKEN_REFRESH_WINDOW_S:
            return "not due"
        if not force and expires_at is None:
            return "no expiry"
        try:
            info = await asyncio.to_thread(self._token_exchange, token)
        except InstagramError as exc:
            await self.say(f"I could not renew the Instagram token. {exc.plain()}")
            return "failed"
        self.db.set_setting("ig_token", info.access_token)
        self.db.set_setting("ig_token_expires_at", str(info.expires_at or ""))
        return "refreshed"

    async def cleanup(self) -> int:
        """Delete source files, keyframes and previews a week after a job ends. Specs and rows stay."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=CLEANUP_AFTER_DAYS)).isoformat(timespec="seconds")
        removed = 0
        for job in self.db.jobs_finished_before(cutoff):
            if self.db.get_setting(f"cleaned:{job['id']}"):
                continue
            prefix = f"jobs/{job['id']}/"
            keys = await asyncio.to_thread(self.storage.list_keys, prefix)
            for key in keys:
                if "/source/" in key or "/keyframes/" in key or key.endswith("_preview.mp4"):
                    await asyncio.to_thread(self.storage.delete, key)
                    removed += 1
            self.db.set_setting(f"cleaned:{job['id']}", now_iso())
        return removed


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
