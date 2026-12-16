"""Modal app: one web endpoint, one worker function, one scheduled function.

Deploy:              modal deploy -m app.modal_app
Set the webhook:     modal run -m app.modal_app::set_webhook
Connect Instagram:   modal run -m app.modal_app::connect_instagram --token <token from Facebook Login>
"""
from __future__ import annotations

from typing import Any

import modal

from .render.beats import FFMPEG_SKILL_COMMIT

APP_NAME = "reel-pipeline"
DATA_DIR = "/data"

app = modal.App(APP_NAME)
secret = modal.Secret.from_name("reel-pipeline")
volume = modal.Volume.from_name("reel-pipeline-data", create_if_missing=True)

# Web: small, no FFmpeg. It is the only container that writes the database.
web_image = (
    modal.Image.debian_slim(python_version="3.12")
    .pip_install_from_requirements("requirements.txt")
    .add_local_python_source("app")
)
# Workers: Ubuntu 24.04 ships FFmpeg 6.1, which ffmpeg-skill needs (Debian 12 has 5.1).
worker_image = (
    modal.Image.from_registry("ubuntu:24.04", add_python="3.12")
    .apt_install("ffmpeg", "fonts-inter", "git", "ca-certificates")
    .run_commands(
        "git init -q /opt/ffmpeg-skill && cd /opt/ffmpeg-skill"
        f" && git fetch -q --depth 1 https://github.com/kajisho5/ffmpeg-skill {FFMPEG_SKILL_COMMIT}"
        " && git checkout -q FETCH_HEAD"
    )
    .pip_install_from_requirements("requirements.txt")
    .pip_install("librosa>=0.10", "soundfile>=0.12")
    .env({"FFMPEG_SKILL_DIR": "/opt/ffmpeg-skill"})
    .add_local_python_source("app")
)


def _internal_headers() -> dict[str, str]:
    import os

    from .gateway import internal_secret

    return {"X-Internal-Secret": internal_secret(os.environ["TELEGRAM_WEBHOOK_SECRET"])}


def _post_internal(url: str, payload: dict[str, Any] | None = None, attempts: int = 5) -> Any:
    """POST to the web endpoint; retried because a lost callback would strand a job."""
    import time

    import httpx

    last: Exception | None = None
    for attempt in range(attempts):
        try:
            resp = httpx.post(url, json=payload or {}, headers=_internal_headers(), timeout=600)
            if resp.status_code < 500:
                return resp
            last = RuntimeError(f"HTTP {resp.status_code}")
        except httpx.HTTPError as exc:
            last = exc
        time.sleep(2 ** attempt)
    raise RuntimeError(f"callback failed after {attempts} attempts: {type(last).__name__}")


# No Modal retries: a publish must never run twice.
@app.function(image=worker_image, secrets=[secret], cpu=4, memory=8192, timeout=3600, retries=0)
def run_stage(stage: str, payload: dict[str, Any], ref: str, attempt: str, callback_url: str) -> None:
    """Run one pipeline stage and report the outcome to the web endpoint."""
    import logging

    from . import stages
    from .config import Settings
    from .storage import R2Storage

    logging.basicConfig(level=logging.INFO)
    outcome = stages.run(stage, payload, R2Storage(Settings.from_env()))
    _post_internal(f"{callback_url}/internal/event", {"ref": ref, "stage": stage, "attempt": attempt, **outcome})


class VolumeCommitter:
    """Commits the volume shortly after each database write, off the event loop.
    Modal also commits in the background and when the container stops."""

    def __init__(self) -> None:
        import threading

        self._dirty = threading.Event()
        threading.Thread(target=self._loop, daemon=True).start()

    def __call__(self) -> None:
        self._dirty.set()

    def _loop(self) -> None:
        import logging
        import time

        while True:
            self._dirty.wait()
            time.sleep(0.5)  # gather a burst of writes into one commit
            self._dirty.clear()
            try:
                volume.commit()
            except Exception:
                logging.getLogger(__name__).exception("volume commit failed")


class ModalWorkers:
    def __init__(self, db: Any) -> None:
        self.db = db

    async def spawn(self, stage: str, payload: dict[str, Any], ref: str, attempt: str) -> None:
        base_url = self.db.get_setting("base_url") or (await web.get_web_url.aio()).rstrip("/")
        await run_stage.spawn.aio(stage, payload, ref, attempt, base_url)


# One container only: SQLite on the volume has a single writer.
@app.function(image=web_image, secrets=[secret], volumes={DATA_DIR: volume}, max_containers=1, timeout=900)
@modal.concurrent(max_inputs=20)
@modal.asgi_app(label="reel-pipeline")
def web():
    import logging

    from .config import Settings
    from .db import Database
    from .gateway import create_app
    from .storage import R2Storage
    from .telegram import Telegram

    logging.basicConfig(level=logging.INFO)
    settings = Settings.from_env()
    db = Database(f"{DATA_DIR}/reels.db", after_write=VolumeCommitter())
    return create_app(settings, db, Telegram(settings.telegram_bot_token), R2Storage(settings), ModalWorkers(db))


@app.function(image=web_image, secrets=[secret], schedule=modal.Cron("17 3 * * *"))
def housekeeping(force_refresh: bool = False) -> None:
    """Daily: renew the Instagram token when under 14 days remain, and delete week-old media.
    `modal run -m app.modal_app::housekeeping --force-refresh` renews it now."""
    url = web.get_web_url().rstrip("/") + "/internal/cron" + ("?force_refresh=1" if force_refresh else "")
    print(_post_internal(url).json())


@app.function(image=web_image, secrets=[secret])
async def set_webhook() -> None:
    """Point Telegram at the deployed endpoint. Run once after the first deploy."""
    from .config import Settings
    from .telegram import Telegram

    settings = Settings.from_env()
    url = (await web.get_web_url.aio()).rstrip("/") + "/telegram/webhook"
    await Telegram(settings.telegram_bot_token).set_webhook(url, settings.telegram_webhook_secret)
    print(f"Webhook set to {url}")


@app.function(image=web_image, secrets=[secret])
def connect_instagram(token: str) -> None:
    """Hand the bot a user token from Facebook Login. It is exchanged for a long-lived
    token and stored in the database; the bot confirms in Telegram."""
    resp = _post_internal(web.get_web_url().rstrip("/") + "/internal/instagram-token", {"token": token}, attempts=2)
    print("Connected." if resp.status_code == 200 else f"Failed: {resp.json().get('detail')}")
