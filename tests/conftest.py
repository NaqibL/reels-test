"""Shared fakes. No test talks to Telegram, R2, Anthropic or Meta."""
from __future__ import annotations

import asyncio
import json
import re
import shutil
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import Database
from app.gateway import create_app
from app import stages
from app.gateway import internal_secret
from app.instagram import AudioMatch, InstagramError, TokenInfo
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
        self.uploads: list[tuple[str, bytes]] = []

    def add_file(self, file_id: str, path: str, content: bytes) -> None:
        self.files[file_id] = content
        self.files[path] = content

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith(f"/file/bot{TOKEN}/"):
            return httpx.Response(200, content=self.files[path.split(f"/file/bot{TOKEN}/")[1]])
        method = path.rsplit("/", 1)[1]
        if request.headers.get("content-type", "").startswith("multipart/"):
            raw = request.read()
            params = {m.group(1).decode(): m.group(2).decode() for m in
                      re.finditer(rb'name="(\w+)"\r\n\r\n(.*?)\r\n--', raw, re.S)}
            if "reply_markup" in params:
                params["reply_markup"] = json.loads(params["reply_markup"])
            self.uploads.append((method, raw))
        else:
            params = json.loads(request.content or b"{}")
        self.calls.append((method, params))
        if method == "getFile":
            return httpx.Response(200, json={"ok": True, "result": {"file_path": f'media/{params["file_id"]}.bin'}})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": len(self.calls)}})

    @property
    def sent(self) -> list[str]:
        return [p["text"] for m, p in self.calls if m == "sendMessage"]

    def last(self, method: str) -> dict[str, Any]:
        return [p for m, p in self.calls if m == method][-1]

    def button(self, label: str) -> str:
        """callback_data of the most recent button with this label."""
        for _, params in reversed(self.calls):
            for row in (params.get("reply_markup") or {}).get("inline_keyboard", []):
                for item in row:
                    if item["text"] == label:
                        return item["callback_data"]
        raise AssertionError(f"no button labelled {label!r}")

    def has_button(self, label: str) -> bool:
        try:
            self.button(label)
            return True
        except AssertionError:
            return False


class FakeStorage:
    """Directory-backed stand-in for R2; read_url returns a local path FFmpeg can open."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def _path(self, key: str) -> Path:
        return self.root / key

    @property
    def objects(self) -> dict[str, bytes]:
        return {str(p.relative_to(self.root)): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

    def put(self, key: str, data: bytes) -> None:
        self._path(key).parent.mkdir(parents=True, exist_ok=True)
        self._path(key).write_bytes(data)

    def upload_file(self, path: Path, key: str, content_type: str | None = None) -> None:
        self._path(key).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, self._path(key))

    def presigned_put(self, key: str, content_type: str, expires_s: int) -> str:
        return f"https://r2.test/{key}?sig=put"

    def presigned_get(self, key: str, expires_s: int) -> str:
        return f"https://r2.test/{key}?sig=get"

    def read_url(self, key: str) -> str:
        return str(self._path(key))

    def download_file(self, key: str, path: Path) -> None:
        shutil.copyfile(self._path(key), path)

    def read_bytes(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    def size(self, key: str) -> int | None:
        return self._path(key).stat().st_size if self._path(key).is_file() else None

    def list_keys(self, prefix: str) -> list[str]:
        return sorted(k for k in self.objects if k.startswith(prefix))

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)


class FakeInstagram:
    """Records calls. Nothing here can reach Instagram."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.search_results: list[AudioMatch] = []
        self.limit = (0, 50)
        self.fail_at: str | None = None
        self.error = InstagramError("Something broke", 2207026)

    def _do(self, name: str, *args: Any) -> None:
        self.calls.append((name, args))
        if self.fail_at == name:
            raise self.error

    def search_audio(self, query: str, limit: int = 5):
        self._do("search_audio", query)
        return self.search_results[:limit]

    def get_audio(self, audio_id: str, audio_type: str = "music"):
        self._do("get_audio", audio_id)
        return AudioMatch(audio_id=audio_id, audio_type=audio_type)

    def publishing_limit(self):
        self._do("publishing_limit")
        return self.limit

    def create_reel_container(self, video_url, caption, audio=None):
        self._do("create_reel_container", video_url, caption, audio)
        return "container-1"

    def create_story_container(self, video_url):
        self._do("create_story_container", video_url)
        return "container-2"

    def wait_for_container(self, container_id, sleep=None):
        self._do("wait_for_container", container_id)

    def publish(self, container_id):
        self._do("publish", container_id)
        return "media-9"

    def permalink(self, media_id):
        self._do("permalink", media_id)
        return "https://www.instagram.com/reel/TEST/"

    def username(self):
        self._do("username")
        return "owner_account"

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]


class QueueWorkers:
    """Collects spawned stages; the test drains them through the real callback route."""

    def __init__(self) -> None:
        self.queue: list[tuple[str, dict[str, Any], str, str]] = []
        self.history: list[tuple[str, dict[str, Any]]] = []

    async def spawn(self, stage: str, payload: dict[str, Any], ref: str, attempt: str) -> None:
        payload = json.loads(json.dumps(payload))  # must survive serialisation, as on Modal
        self.queue.append((stage, payload, ref, attempt))
        self.history.append((stage, payload))


class Env:
    def __init__(self, tmp_path: Path, instagram: bool = False) -> None:
        meta = dict(meta_app_id="app", meta_app_secret="shh", ig_user_id="178", graph_api_version="v99.0") if instagram else {}
        self.settings = Settings(
            telegram_bot_token=TOKEN, telegram_webhook_secret=SECRET, owner_telegram_id=OWNER,
            r2_account_id="acc", r2_access_key_id="k", r2_secret_access_key="s", r2_bucket="b", **meta,
        )
        self.db = Database(tmp_path / "reels.db")
        self.tg = FakeTelegramServer()
        self.storage = FakeStorage(tmp_path / "r2")
        self.workers = QueueWorkers()
        self.ig = FakeInstagram()
        self.planner_client: Any = None
        self.http: httpx.Client | None = None
        self.exchanged: list[str] = []
        self.exchange_error: InstagramError | None = None
        telegram = Telegram(TOKEN, httpx.AsyncClient(transport=httpx.MockTransport(self.tg.handler)))
        self.app = create_app(self.settings, self.db, telegram, self.storage, self.workers,
                              instagram_factory=lambda token: self.ig, token_exchange=self._exchange)
        self.client = TestClient(self.app)
        self.pipeline = self.app.state.bot.pipeline
        self._update_id = 0
        if instagram:
            self.db.set_setting("ig_token", "LONG-LIVED-TOKEN")

    def _exchange(self, token: str) -> TokenInfo:
        self.exchanged.append(token)
        if self.exchange_error:
            raise self.exchange_error
        return TokenInfo(access_token=f"renewed-{len(self.exchanged)}", expires_at=4102444800.0)

    # --- Telegram input ---------------------------------------------------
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

    def tap(self, label: str | None = None, data: str | None = None) -> httpx.Response:
        self._update_id += 1
        return self.post_update({"update_id": self._update_id, "callback_query": {
            "id": f"cb{self._update_id}", "from": {"id": OWNER}, "data": data or self.tg.button(label or ""),
            "message": {"message_id": 1},
        }})

    def add_fixture_assets(self, *names: str) -> None:
        """Put fixture files straight into storage with asset rows, as an upload would."""
        if self.pipeline.orch.open_job() is None:
            self.text("/new")
        job_id = self.pipeline.orch.open_job()["id"]
        for name in names:
            key = f"jobs/{job_id}/source/{name}"
            self.storage.put(key, (FIXTURES / name).read_bytes())
            self.db.add_asset(job_id, "image" if name.endswith(".jpg") else "video", key, name, 1)

    # --- workers ------------------------------------------------------------
    def execute(self, stage: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            if stage == "plan":
                spec = stages.plan(stages.PlanRequest.model_validate(payload), self.storage,
                                   client=self.planner_client, model="test-model")
                return {"ok": True, "result": {"spec": spec.model_dump()}}
            if stage == "publish":
                req = stages.PublishRequest.model_validate(payload)
                return {"ok": True, "result": stages.publish_stage(req, self.storage, client=self.ig, sleep=lambda s: None)}
            if stage == "beats":
                req = stages.BeatsRequest.model_validate(payload)
                return {"ok": True, "result": stages.beats_stage(req, self.storage, http=self.http)}
            return {"ok": True, "result": stages.execute(stage, payload, self.storage)}
        except stages.StageError as exc:
            return {"ok": False, "error": str(exc)}

    def run_workers(self, limit: int = 20) -> list[str]:
        """Run queued stages until none are left; returns the stages that ran."""
        ran = []
        headers = {"X-Internal-Secret": internal_secret(SECRET)}
        while self.workers.queue and len(ran) < limit:
            stage, payload, ref, attempt = self.workers.queue.pop(0)
            outcome = self.execute(stage, payload)
            resp = self.client.post("/internal/event", headers=headers,
                                    json={"ref": ref, "stage": stage, "attempt": attempt, **outcome})
            assert resp.status_code == 200
            ran.append(stage)
        return ran


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


@pytest.fixture
def ig_env(tmp_path: Path) -> Env:
    return Env(tmp_path, instagram=True)
