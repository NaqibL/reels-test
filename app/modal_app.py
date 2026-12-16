"""Modal app: image, volume, secret and the web endpoint.

Deploy:        modal deploy -m app.modal_app
Set webhook:   modal run -m app.modal_app::set_webhook
"""
from __future__ import annotations

import modal

APP_NAME = "reel-pipeline"
DATA_DIR = "/data"

app = modal.App(APP_NAME)
image = (
    modal.Image.debian_slim(python_version="3.12")
    .pip_install_from_requirements("requirements.txt")
    .add_local_python_source("app")
)
volume = modal.Volume.from_name("reel-pipeline-data", create_if_missing=True)
secret = modal.Secret.from_name("reel-pipeline")


# One container only: SQLite on the volume has a single writer.
@app.function(image=image, secrets=[secret], volumes={DATA_DIR: volume}, max_containers=1, timeout=600)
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
    db = Database(f"{DATA_DIR}/reels.db", after_write=volume.commit)
    return create_app(settings, db, Telegram(settings.telegram_bot_token), R2Storage(settings))


@app.function(image=image, secrets=[secret])
async def set_webhook() -> None:
    """Point Telegram at the deployed endpoint. Run once after the first deploy."""
    from .config import Settings
    from .telegram import Telegram

    settings = Settings.from_env()
    url = (await web.get_web_url.aio()).rstrip("/") + "/telegram/webhook"
    await Telegram(settings.telegram_bot_token).set_webhook(url, settings.telegram_webhook_secret)
    print(f"Webhook set to {url}")
