"""Shared fakes. No test talks to Telegram, R2, Anthropic or Meta."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import Database
from app.gateway import create_app
from app.telegram import Telegram

OWNER = 111
SECRET = "hook-secret"
TOKEN = "123:TESTTOKEN"
FIXTURES = Path(__file__).parent / "fixtures"


class FakeTelegramServer:
    """Stands in for api.telegram.org behind an httpx mock transport."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.files: dict[str, bytes] = {}

    def add_file(self, file_id: str, path: str, content: bytes) -> None:
        self.files[file_id] = content
        self.files[path] = content

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith(f"/file/bot{TOKEN}/"):
            return httpx.Response(200, content=self.files[path.split(f"/file/bot{TOKEN}/")[1]])
        method = path.rsplit("/", 1)[1]
        params = json.loads(request.content or b"{}")
        self.calls.append((method, params))
        if method == "getFile":
            return httpx.Response(200, json={"ok": True, "result": {"file_path": f'media/{params["file_id"]}.bin'}})
        return httpx.Response(200, json={"ok": True, "result": {}})

    @property
    def sent(self) -> list[str]:
        return [p["text"] for m, p in self.calls if m == "sendMessage"]


class FakeStorage:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def upload_file(self, path: Path, key: str, content_type: str | None = None) -> None:
        self.objects[key] = Path(path).read_bytes()

    def presigned_put(self, key: str, content_type: str, expires_s: int) -> str:
        return f"https://r2.test/{key}?sig=put"

    def presigned_get(self, key: str, expires_s: int) -> str:
        return f"https://r2.test/{key}?sig=get"

    def size(self, key: str) -> int | None:
        return len(self.objects[key]) if key in self.objects else None

    def delete(self, key: str) -> None:
        self.objects.pop(key, None)


class Env:
    def __init__(self, tmp_path: Path) -> None:
        self.settings = Settings(
            telegram_bot_token=TOKEN, telegram_webhook_secret=SECRET, owner_telegram_id=OWNER,
            r2_account_id="acc", r2_access_key_id="k", r2_secret_access_key="s", r2_bucket="b",
        )
        self.db = Database(tmp_path / "reels.db")
        self.tg = FakeTelegramServer()
        self.storage = FakeStorage()
        telegram = Telegram(TOKEN, httpx.AsyncClient(transport=httpx.MockTransport(self.tg.handler)))
        self.app = create_app(self.settings, self.db, telegram, self.storage)
        self.client = TestClient(self.app)
        self._update_id = 0

    def send(self, message: dict[str, Any], *, user: int = OWNER, secret: str = SECRET) -> httpx.Response:
        self._update_id += 1
        update = {"update_id": self._update_id, "message": {"from": {"id": user}, "chat": {"id": user}, **message}}
        return self.post_update(update, secret)

    def post_update(self, update: dict[str, Any], secret: str = SECRET) -> httpx.Response:
        return self.client.post(
            "/telegram/webhook", json=update, headers={"X-Telegram-Bot-Api-Secret-Token": secret}
        )

    def text(self, text: str, **kw: Any) -> httpx.Response:
        return self.send({"text": text}, **kw)


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)
