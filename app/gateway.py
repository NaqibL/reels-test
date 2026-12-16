"""Bot gateway: FastAPI routes for the Telegram webhook and the large-file upload page.

Checks the allowlist, parses messages and button taps, and sends replies.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import mimetypes
import secrets
import tempfile
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from .config import (
    TELEGRAM_DOWNLOAD_LIMIT,
    UPLOAD_LINK_TTL_S,
    UPLOAD_MAX_FILES,
    UPLOAD_SIZE_LIMIT,
    Settings,
)
from .db import Database
from .instagram import InstagramError
from .orchestrator import JobState, Pipeline, Workers
from .storage import Storage, source_key
from .telegram import Telegram, TelegramError

log = logging.getLogger(__name__)

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp"}
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi", ".mts", ".3gp"}

HELP = (
    "Send me photos and video clips, tell me what you want, then send /go.\n\n"
    "/new - start a new edit\n"
    "/upload - link for files too big for Telegram (over 20 MB)\n"
    "/go - I have sent everything, make the edit\n"
    "/status - where the current edit is\n"
    "/cancel - drop the current edit\n"
    "/audio <name> - search Instagram audio\n"
    "/saveaudio <number> <nickname> - save a search result\n"
    "/audios - list saved audio"
)
BUSY = {
    JobState.ANALYSING: "I am still reading your files.",
    JobState.PLANNING: "I am still planning the edit.",
    JobState.RENDERING_PREVIEW: "The preview is still rendering.",
    JobState.RENDERING_FINAL: "The final file is still rendering.",
    JobState.PUBLISHING: "It is still publishing.",
}


def internal_secret(webhook_secret: str) -> str:
    """Shared secret for worker and cron callbacks, derived so no extra variable is needed."""
    return hmac.new(webhook_secret.encode(), b"internal", hashlib.sha256).hexdigest()


def media_kind(mime: str | None, filename: str | None) -> str | None:
    """'image', 'video' or None, from the MIME type and then the file extension."""
    if mime:
        if mime.startswith("image/"):
            return "image"
        if mime.startswith("video/"):
            return "video"
    ext = Path(filename or "").suffix.lower()
    if ext in IMAGE_EXT:
        return "image"
    if ext in VIDEO_EXT:
        return "video"
    return None


def human_size(n: int | None) -> str:
    if n is None:
        return "unknown size"
    if n >= 1000**3:
        return f"{n / 1000**3:.1f} GB"
    if n >= 1000**2:
        return f"{n / 1000**2:.0f} MB"
    return f"{max(n // 1000, 1)} KB"


class SignRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    content_type: str = Field(default="", max_length=100)
    size: int = Field(gt=0)


class Bot:
    """Handles one Telegram update at a time for the single allowlisted owner."""

    def __init__(self, settings: Settings, db: Database, telegram: Telegram, storage: Storage,
                 workers: Workers, **pipeline_options: Any) -> None:
        self.settings = settings
        self.db = db
        self.tg = telegram
        self.storage = storage
        self.pipeline = Pipeline(settings, db, telegram, storage, workers, **pipeline_options)
        self.orch = self.pipeline.orch
        self._seen: OrderedDict[int, None] = OrderedDict()
        # Albums arrive as several updates at once; handle them one at a time.
        self._lock = asyncio.Lock()

    @property
    def owner(self) -> int:
        return self.settings.owner_telegram_id

    async def say(self, text: str, reply_markup: dict[str, Any] | None = None) -> None:
        await self.tg.send_message(self.owner, text, reply_markup)

    # --- updates --------------------------------------------------------
    async def handle_update(self, update: dict[str, Any], base_url: str) -> None:
        update_id = update.get("update_id")
        if isinstance(update_id, int):
            if update_id in self._seen:
                return  # Telegram retried a delivery we already handled.
            self._seen[update_id] = None
            while len(self._seen) > 500:
                self._seen.popitem(last=False)

        message = update.get("message")
        callback = update.get("callback_query")
        sender = (message or callback or {}).get("from", {}).get("id")
        if sender != self.owner:
            log.warning("ignored update %s from user %s", update_id, sender)
            return

        async with self._lock:
            if callback:
                await self.handle_callback(callback)
            elif message:
                await self.handle_message(message, base_url)

    async def handle_message(self, message: dict[str, Any], base_url: str) -> None:
        text = (message.get("text") or "").strip()
        if text.startswith("/"):
            command, _, argument = text.partition(" ")
            await self.handle_command(command.split("@")[0].lower(), argument.strip(), base_url)
            return

        media = self.extract_media(message)
        if media is not None:
            await self.ingest_telegram_media(media, (message.get("caption") or "").strip())
            return
        if any(k in message for k in ("document", "audio", "voice", "sticker", "video_note")):
            await self.say("I can only use photos and videos.")
            return
        if text:
            await self.handle_text(text)

    async def handle_text(self, text: str) -> None:
        job = self.orch.open_job()
        if job is None:
            await self.say("No edit is open. Send photos or clips to start one, or /new.")
        elif job["state"] == JobState.COLLECTING:
            self.orch.add_to_brief(job["id"], text)
            await self.say("Added to the brief. Send /go when you have sent everything.")
        elif job["state"] == JobState.AWAITING_REVIEW:
            await self.pipeline.revise(job, text)
        elif job["state"] == JobState.AWAITING_DELIVERY:
            self.pipeline.set_post_caption(job["id"], text)
            await self.say("Caption saved for the Instagram post.")
        elif job["state"] == JobState.FAILED:
            await self.say(f'Edit #{job["id"]} stopped with an error. Send /retry to try again or /cancel to drop it.')
        else:
            await self.say(f'{BUSY.get(JobState(job["state"]), "I am still working.")} I will message you when it is done.')

    # --- buttons --------------------------------------------------------
    async def handle_callback(self, callback: dict[str, Any]) -> None:
        action, _, rest = str(callback.get("data", "")).partition(":")
        parts = rest.split(":")
        job = self.db.get_job(int(parts[0])) if parts[0].isdigit() else None
        toast: str | None = None
        if job is None:
            toast = "That edit no longer exists."
        elif action == "approve" and len(parts) == 2:
            toast = await self.pipeline.approve(job, int(parts[1]))
        elif action == "revise":
            toast = None if job["state"] == JobState.AWAITING_REVIEW else "That preview is out of date."
            if toast is None:
                await self.say("Tell me what to change.")
        elif action == "cancel":
            if job["state"] in (JobState.DONE, JobState.CANCELLED):
                toast = "That edit is already closed."
            else:
                self.orch.transition(job["id"], JobState.CANCELLED)
                await self.say(f'Cancelled edit #{job["id"]}.')
        elif action == "file":
            toast = await self.pipeline.send_file(job)
        elif action == "pub" and len(parts) == 2 and parts[1] in ("reel", "story"):
            toast = await self.pipeline.confirm_publish(job, parts[1])
        elif action == "confirm" and len(parts) == 3 and parts[1] in ("reel", "story") and parts[2].isdigit():
            toast = await self.pipeline.publish(job, parts[1], int(parts[2]))
        elif action == "back":
            if job["state"] == JobState.AWAITING_DELIVERY:
                await self.pipeline._send_delivery_prompt(job["id"])
        elif action == "retry":
            toast = await self.pipeline.retry(job)
        else:
            toast = "I did not understand that button."
        await self.tg.answer_callback_query(callback["id"], toast)
        message = callback.get("message") or {}
        # One-shot buttons: remove them once used so a second tap cannot act twice.
        if toast is None and action in ("approve", "cancel", "file", "confirm", "retry") and message.get("message_id"):
            await self.tg.clear_buttons(self.owner, message["message_id"])

    # --- commands -------------------------------------------------------
    async def handle_command(self, command: str, argument: str, base_url: str) -> None:
        job = self.orch.open_job()
        if command in ("/start", "/help"):
            await self.say(HELP)
        elif command == "/new":
            if job is not None:
                count = len(self.db.list_assets(job["id"]))
                await self.say(f'Edit #{job["id"]} is still open with {count} file(s). Keep sending, or /cancel it first.')
                return
            job = self.orch.start_job()
            await self.say(f'Started edit #{job["id"]}. Send photos and clips, then tell me what you want.')
        elif command == "/status":
            await self.say(self.describe(job) if job else "No edit is open.")
        elif command == "/cancel":
            if job is None:
                await self.say("No edit is open.")
                return
            self.orch.transition(job["id"], JobState.CANCELLED)
            await self.say(f'Cancelled edit #{job["id"]}.')
        elif command == "/upload":
            if job is None:
                job = self.orch.start_job()
            elif job["state"] != JobState.COLLECTING:
                await self.say(f'Edit #{job["id"]} is no longer taking files.')
                return
            token = self.create_upload_token(job["id"])
            await self.say(
                f'Upload link for edit #{job["id"]} (works once, for 30 minutes):\n{base_url}/upload/{token}'
            )
        elif command == "/go":
            if job is None:
                await self.say("No edit is open. Send photos or clips first.")
            elif job["state"] != JobState.COLLECTING:
                await self.say(f'Edit #{job["id"]} is already under way. /status shows where it is.')
            else:
                if argument:
                    self.orch.add_to_brief(job["id"], argument)
                await self.pipeline.start(job)
        elif command == "/retry":
            toast = await self.pipeline.retry(job) if job else "No edit is open."
            if toast:
                await self.say(toast)
        elif command == "/audio":
            await self.pipeline.audio_search(argument)
        elif command == "/saveaudio":
            await self.pipeline.save_audio(argument)
        elif command == "/audios":
            await self.pipeline.list_audios()
        else:
            await self.say("I do not know that command. /help lists what I can do.")

    def describe(self, job: dict[str, Any]) -> str:
        assets = self.db.list_assets(job["id"])
        videos = sum(1 for a in assets if a["kind"] == "video")
        lines = [
            f'Edit #{job["id"]}: {job["state"].replace("_", " ")}',
            f"{videos} video(s), {len(assets) - videos} photo(s)",
        ]
        if job["brief"]:
            lines.append(f'Brief: {job["brief"]}')
        if job["state"] == JobState.FAILED:
            lines.append(f'Failed at {job["failed_stage"]}: {job["error"]}')
        return "\n".join(lines)

    # --- media from Telegram -------------------------------------------
    @staticmethod
    def extract_media(message: dict[str, Any]) -> dict[str, Any] | None:
        """Normalise a photo, video, animation or media document into one dict."""
        if message.get("photo"):
            best = max(message["photo"], key=lambda p: p.get("width", 0) * p.get("height", 0))
            return {"kind": "image", "file_id": best["file_id"], "size": best.get("file_size"),
                    "name": None, "mime": "image/jpeg"}
        for field in ("video", "animation", "document"):
            item = message.get(field)
            if not item:
                continue
            kind = "video" if field != "document" else media_kind(item.get("mime_type"), item.get("file_name"))
            if kind is None:
                return None
            return {"kind": kind, "file_id": item["file_id"], "size": item.get("file_size"),
                    "name": item.get("file_name"), "mime": item.get("mime_type")}
        return None

    async def ingest_telegram_media(self, media: dict[str, Any], caption: str) -> None:
        job = self.orch.open_job()
        if job is None:
            job = self.orch.start_job()
        elif job["state"] != JobState.COLLECTING:
            await self.say(f'Edit #{job["id"]} is no longer taking files. /cancel it to start another.')
            return

        if (media["size"] or 0) > TELEGRAM_DOWNLOAD_LIMIT:
            await self.say(
                f'That file is {human_size(media["size"])}, over the 20 MB I can fetch from Telegram. '
                "Send /upload for a link."
            )
            return

        try:
            info = await self.tg.get_file(media["file_id"])
        except TelegramError as exc:
            if "too big" in exc.description.lower():
                await self.say("That file is too big to fetch from Telegram. Send /upload for a link.")
                return
            raise
        file_path = info["file_path"]
        name = media["name"] or Path(file_path).name
        key = source_key(job["id"], name)
        content_type = media["mime"] or mimetypes.guess_type(name)[0]
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / "download"
            size = await self.tg.download(file_path, local)
            await asyncio.to_thread(self.storage.upload_file, local, key, content_type)
        self.db.add_asset(job["id"], media["kind"], key, name, size)
        if caption:
            self.orch.add_to_brief(job["id"], caption)
        count = len(self.db.list_assets(job["id"]))
        label = "photo" if media["kind"] == "image" else "clip"
        await self.say(f'Saved {label} to edit #{job["id"]} ({count} file(s) so far).')

    # --- upload links ---------------------------------------------------
    @staticmethod
    def _token_key(token: str) -> str:
        return "upload:" + hashlib.sha256(token.encode()).hexdigest()

    def create_upload_token(self, job_id: int) -> str:
        token = secrets.token_urlsafe(24)
        self.db.set_json(
            self._token_key(token),
            {"job_id": job_id, "expires_at": time.time() + UPLOAD_LINK_TTL_S, "used": False, "files": []},
        )
        return token

    def load_upload_token(self, token: str) -> dict[str, Any]:
        record = self.db.get_json(self._token_key(token))
        if record is None or record["used"] or record["expires_at"] < time.time():
            raise HTTPException(404, "This link has expired or was already used. Send /upload for a new one.")
        job = self.db.get_job(record["job_id"])
        if job is None or job["state"] != JobState.COLLECTING:
            raise HTTPException(404, "That edit is no longer taking files.")
        return record

    def sign_upload(self, token: str, req: SignRequest) -> dict[str, str]:
        record = self.load_upload_token(token)
        kind = media_kind(req.content_type, req.name)
        if kind is None:
            raise HTTPException(400, "Only photos and videos can be uploaded.")
        if req.size > UPLOAD_SIZE_LIMIT:
            raise HTTPException(400, f"Files over {human_size(UPLOAD_SIZE_LIMIT)} are not supported.")
        if len(record["files"]) >= UPLOAD_MAX_FILES:
            raise HTTPException(400, f"One link takes at most {UPLOAD_MAX_FILES} files.")
        content_type = req.content_type or mimetypes.guess_type(req.name)[0] or "application/octet-stream"
        key = source_key(record["job_id"], req.name)
        record["files"].append({"key": key, "name": req.name, "kind": kind})
        self.db.set_json(self._token_key(token), record)
        remaining = max(int(record["expires_at"] - time.time()), 60)
        return {"url": self.storage.presigned_put(key, content_type, remaining), "content_type": content_type}

    async def complete_upload(self, token: str) -> dict[str, int]:
        async with self._lock:
            record = self.load_upload_token(token)
            added, total = 0, 0
            for f in record["files"]:
                size = await asyncio.to_thread(self.storage.size, f["key"])
                if size is None:
                    continue  # signed but never uploaded
                self.db.add_asset(record["job_id"], f["kind"], f["key"], f["name"], size)
                added += 1
                total += size
            if added == 0:
                raise HTTPException(400, "No uploaded files were found.")
            record["used"] = True
            self.db.set_json(self._token_key(token), record)
            count = len(self.db.list_assets(record["job_id"]))
        await self.say(
            f'Added {added} uploaded file(s), {human_size(total)}, to edit #{record["job_id"]} ({count} so far).'
        )
        return {"added": added}


UPLOAD_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Upload clips</title>
<style>
body{font:16px/1.4 system-ui,sans-serif;max-width:32rem;margin:2rem auto;padding:0 1rem}
button,input{font:inherit}button{padding:.6rem 1.2rem;margin-top:1rem}
li{margin:.3rem 0}.err{color:#b00020}
</style></head><body>
<h1>Upload clips</h1>
<p>Choose your photos and videos, then press Upload. Keep this page open until it says done.</p>
<input id="files" type="file" multiple accept="image/*,video/*,.heic,.heif,.mov,.mp4">
<div><button id="go">Upload</button></div>
<ul id="list"></ul><p id="status"></p>
<script>
const base = location.pathname.replace(/\\/$/, "");
const status = document.getElementById("status");
function put(url, type, file, li) {
  return new Promise((resolve, reject) => {
    const x = new XMLHttpRequest();
    x.open("PUT", url);
    x.setRequestHeader("Content-Type", type);
    x.upload.onprogress = e => { li.textContent = file.name + " " + Math.round(100 * e.loaded / e.total) + "%"; };
    x.onload = () => x.status < 300 ? resolve() : reject(new Error("storage refused the file (" + x.status + ")"));
    x.onerror = () => reject(new Error("connection lost"));
    x.send(file);
  });
}
document.getElementById("go").onclick = async () => {
  const files = [...document.getElementById("files").files];
  if (!files.length) { status.textContent = "Choose at least one file."; return; }
  document.getElementById("go").disabled = true;
  let ok = 0;
  for (const file of files) {
    const li = document.createElement("li");
    li.textContent = file.name;
    document.getElementById("list").append(li);
    try {
      const r = await fetch(base + "/sign", {method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({name: file.name, content_type: file.type, size: file.size})});
      const body = await r.json();
      if (!r.ok) throw new Error(body.detail || "could not start the upload");
      await put(body.url, body.content_type, file, li);
      li.textContent = file.name + " uploaded";
      ok++;
    } catch (e) { li.textContent = file.name + ": " + e.message; li.className = "err"; }
  }
  if (ok) {
    const r = await fetch(base + "/complete", {method: "POST"});
    status.textContent = r.ok ? "Done. " + ok + " file(s) added. You can close this page."
                              : "Upload finished but could not be attached. Send /upload for a new link.";
  } else { status.textContent = "Nothing was uploaded."; document.getElementById("go").disabled = false; }
};
</script></body></html>"""


def public_base_url(request: Request) -> str:
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    scheme = "http" if host.split(":")[0] in ("localhost", "127.0.0.1", "testserver") else "https"
    return f"{scheme}://{host}"


class TokenBody(BaseModel):
    token: str = Field(min_length=20)


def create_app(settings: Settings, db: Database, telegram: Telegram, storage: Storage,
               workers: Workers, **pipeline_options: Any) -> FastAPI:
    app = FastAPI(title="reel-pipeline", docs_url=None, redoc_url=None, openapi_url=None)
    bot = Bot(settings, db, telegram, storage, workers, **pipeline_options)
    app.state.bot = bot
    secret = internal_secret(settings.telegram_webhook_secret)

    def check_internal(request: Request) -> None:
        given = request.headers.get("x-internal-secret", "")
        if not hmac.compare_digest(given.encode(), secret.encode()):
            raise HTTPException(403, "forbidden")

    @app.post("/internal/event")
    async def internal_event(request: Request) -> dict[str, bool]:
        """A worker reports that a stage finished."""
        check_internal(request)
        event = await request.json()
        async with bot._lock:
            try:
                await bot.pipeline.handle_event(event)
            except Exception:
                log.exception("failed to handle event for %s", event.get("ref"))
                try:
                    await bot.say("Something went wrong after a step finished. Send /status to see where things are.")
                except Exception:
                    log.exception("could not report the failure to the owner")
        return {"ok": True}

    @app.post("/internal/instagram-token")
    async def internal_token(request: Request, body: TokenBody) -> dict[str, Any]:
        check_internal(request)
        try:
            return await bot.pipeline.set_instagram_token(body.token)
        except InstagramError as exc:
            raise HTTPException(400, exc.plain()) from None

    @app.post("/internal/cron")
    async def internal_cron(request: Request) -> dict[str, Any]:
        """Scheduled housekeeping: renew the Instagram token when due, delete old media."""
        check_internal(request)
        force = request.query_params.get("force_refresh") == "1"
        async with bot._lock:
            token = await bot.pipeline.refresh_token_if_needed(force=force)
            removed = await bot.pipeline.cleanup()
        return {"token": token, "removed": removed}

    @app.get("/health")
    async def health() -> dict[str, bool]:
        return {"ok": True}

    @app.post("/telegram/webhook")
    async def webhook(request: Request) -> dict[str, bool]:
        given = request.headers.get("x-telegram-bot-api-secret-token", "")
        if not hmac.compare_digest(given.encode(), settings.telegram_webhook_secret.encode()):
            raise HTTPException(403, "forbidden")
        update = await request.json()
        try:
            base_url = public_base_url(request)
            if db.get_setting("base_url") != base_url:
                db.set_setting("base_url", base_url)
            await bot.handle_update(update, base_url)
        except Exception:
            # Always answer 200, or Telegram redelivers the same update repeatedly.
            log.exception("failed to handle update %s", update.get("update_id"))
            try:
                await bot.say("Something went wrong handling that. Please try again.")
            except Exception:
                log.exception("could not report the failure to the owner")
        return {"ok": True}

    @app.get("/upload/{token}", response_class=HTMLResponse)
    async def upload_page(token: str) -> str:
        bot.load_upload_token(token)
        return UPLOAD_PAGE

    @app.post("/upload/{token}/sign")
    async def upload_sign(token: str, req: SignRequest) -> dict[str, str]:
        return bot.sign_upload(token, req)

    @app.post("/upload/{token}/complete")
    async def upload_complete(token: str) -> dict[str, int]:
        return await bot.complete_upload(token)

    return app
