"""Telegram Bot API helpers. Plain HTTP with httpx; the token never reaches a log."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import httpx

API = "https://api.telegram.org"

# httpx logs full request URLs at INFO, and Bot API URLs contain the token.
logging.getLogger("httpx").setLevel(logging.WARNING)


class TelegramError(Exception):
    def __init__(self, method: str, description: str, code: int | None = None) -> None:
        super().__init__(f"Telegram {method} failed: {description}")
        self.method, self.description, self.code = method, description, code


class Telegram:
    def __init__(self, token: str, client: httpx.AsyncClient | None = None) -> None:
        self._token = token
        self._client = client or httpx.AsyncClient(timeout=httpx.Timeout(60, connect=10))

    async def call(self, method: str, **params: Any) -> Any:
        payload = {k: v for k, v in params.items() if v is not None}
        try:
            resp = await self._client.post(f"{API}/bot{self._token}/{method}", json=payload)
            data = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            # Never chain the original: its message contains the URL and so the token.
            raise TelegramError(method, type(exc).__name__) from None
        if not data.get("ok"):
            raise TelegramError(method, str(data.get("description", "unknown error")), data.get("error_code"))
        return data["result"]

    async def send_message(self, chat_id: int, text: str, reply_markup: dict[str, Any] | None = None) -> Any:
        return await self.call(
            "sendMessage", chat_id=chat_id, text=text, reply_markup=reply_markup,
            link_preview_options={"is_disabled": True},
        )

    async def answer_callback_query(self, callback_query_id: str, text: str | None = None) -> Any:
        return await self.call("answerCallbackQuery", callback_query_id=callback_query_id, text=text)

    async def get_file(self, file_id: str) -> dict[str, Any]:
        return await self.call("getFile", file_id=file_id)

    async def download(self, file_path: str, dest: Path) -> int:
        """Stream a file (from getFile's file_path) to disk and return its size."""
        size = 0
        try:
            async with self._client.stream("GET", f"{API}/file/bot{self._token}/{file_path}") as resp:
                if resp.status_code != 200:
                    raise TelegramError("download", f"HTTP {resp.status_code}", resp.status_code)
                with dest.open("wb") as fh:
                    async for chunk in resp.aiter_bytes():
                        fh.write(chunk)
                        size += len(chunk)
        except httpx.HTTPError as exc:
            raise TelegramError("download", type(exc).__name__) from None
        return size

    async def set_webhook(self, url: str, secret_token: str) -> Any:
        return await self.call(
            "setWebhook", url=url, secret_token=secret_token,
            allowed_updates=["message", "callback_query"], drop_pending_updates=True,
        )
