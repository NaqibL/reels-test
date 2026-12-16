"""Instagram Graph API client (Facebook Login): audio search, containers, publishing, tokens.

Only the official Graph API is used. Publish calls are never retried automatically,
because a retry can double-post.

NOTE: Meta's documentation could not be reached when this was written. Endpoints and
fields follow the project's build spec; check them against the Instagram Audio API and
Content Publishing pages before the first real publish.
"""
from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from typing import Any

import httpx
from pydantic import BaseModel

GRAPH = "https://graph.facebook.com"
AUTH_ERROR_CODES = {102, 190}
POLL_INTERVAL_S = 5
POLL_TIMEOUT_S = 300

# Graph API URLs carry the access token as a query parameter; keep them out of logs.
logging.getLogger("httpx").setLevel(logging.WARNING)


class InstagramError(Exception):
    def __init__(self, message: str, code: int | None = None, subcode: int | None = None) -> None:
        super().__init__(message)
        self.message, self.code, self.subcode = message, code, subcode

    @property
    def is_auth(self) -> bool:
        return self.code in AUTH_ERROR_CODES

    def plain(self) -> str:
        """Meta's message and code, worded for the owner."""
        code = f" (code {self.code})" if self.code is not None else ""
        if self.is_auth:
            return f"Instagram rejected the access token{code}: {self.message}. Connect Instagram again (see SETUP.md)."
        return f"Instagram said: {self.message}{code}"


class AudioMatch(BaseModel):
    audio_id: str
    audio_type: str
    title: str | None = None
    artist: str | None = None
    duration_ms: int | None = None
    download_url: str | None = None


class TokenInfo(BaseModel):
    access_token: str
    expires_at: float | None = None  # epoch seconds


class Instagram:
    def __init__(self, token: str, ig_user_id: str, api_version: str, client: httpx.Client | None = None) -> None:
        self._token = token
        self.ig_user_id = ig_user_id
        self.base = f"{GRAPH}/{api_version}"
        self._client = client or httpx.Client(timeout=httpx.Timeout(60, connect=10))

    def _request(self, method: str, path: str, **params: Any) -> dict[str, Any]:
        params = {k: v for k, v in params.items() if v is not None}
        params["access_token"] = self._token
        try:
            if method == "GET":
                resp = self._client.get(f"{self.base}/{path}", params=params)
            else:
                resp = self._client.post(f"{self.base}/{path}", data=params)
            body = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            # Never chain: the original message contains the URL and so the token.
            raise InstagramError(f"could not reach Instagram ({type(exc).__name__})") from None
        if isinstance(body, dict) and "error" in body:
            err = body["error"]
            message = err.get("error_user_msg") or err.get("message") or "unknown error"
            raise InstagramError(str(message), err.get("code"), err.get("error_subcode"))
        if resp.status_code >= 400:
            raise InstagramError(f"HTTP {resp.status_code}")
        return body if isinstance(body, dict) else {"data": body}

    # --- audio ----------------------------------------------------------
    @staticmethod
    def _audio(item: dict[str, Any], audio_type: str) -> AudioMatch:
        return AudioMatch(
            audio_id=str(item.get("audio_id") or item.get("id")),
            audio_type=item.get("audio_type") or audio_type,
            title=item.get("title"),
            artist=item.get("display_artist") or item.get("ig_username"),
            duration_ms=item.get("duration_in_ms"),
            download_url=item.get("download_url"),
        )

    def search_audio(self, query: str, limit: int = 5) -> list[AudioMatch]:
        """Search music and original sounds, merged with music first."""
        found: list[AudioMatch] = []
        for audio_type in ("music", "original_sound"):
            body = self._request("GET", "ig_audio", audio_type=audio_type, user_id=self.ig_user_id, search_query=query)
            found += [self._audio(item, audio_type) for item in body.get("data", [])]
        unique = {m.audio_id: m for m in reversed(found)}
        ordered = [m for m in found if unique.get(m.audio_id) is m]
        return ordered[:limit]

    def get_audio(self, audio_id: str, audio_type: str = "music") -> AudioMatch:
        return self._audio(self._request("GET", audio_id), audio_type)

    # --- publishing -----------------------------------------------------
    def publishing_limit(self) -> tuple[int, int | None]:
        body = self._request("GET", f"{self.ig_user_id}/content_publishing_limit", fields="quota_usage,config")
        row = (body.get("data") or [{}])[0]
        return int(row.get("quota_usage", 0)), (row.get("config") or {}).get("quota_total")

    def create_reel_container(self, video_url: str, caption: str, audio: dict[str, Any] | None = None) -> str:
        body = self._request(
            "POST", f"{self.ig_user_id}/media", media_type="REELS", video_url=video_url,
            caption=caption or None, share_to_feed="true",
            audio_configuration=json.dumps(audio) if audio else None,
        )
        return str(body["id"])

    def create_story_container(self, video_url: str) -> str:
        return str(self._request("POST", f"{self.ig_user_id}/media", media_type="STORIES", video_url=video_url)["id"])

    def wait_for_container(self, container_id: str, sleep: Callable[[float], None] = time.sleep) -> None:
        """Poll every 5 seconds for up to 5 minutes until Meta has processed the upload."""
        for _ in range(POLL_TIMEOUT_S // POLL_INTERVAL_S):
            body = self._request("GET", container_id, fields="status_code,status")
            code = body.get("status_code")
            if code == "FINISHED":
                return
            if code in ("ERROR", "EXPIRED"):
                raise InstagramError(f"Instagram could not process the video: {body.get('status') or code}")
            sleep(POLL_INTERVAL_S)
        raise InstagramError("Instagram was still processing the video after 5 minutes")

    def publish(self, container_id: str) -> str:
        return str(self._request("POST", f"{self.ig_user_id}/media_publish", creation_id=container_id)["id"])

    def permalink(self, media_id: str) -> str | None:
        return self._request("GET", media_id, fields="permalink").get("permalink")

    def username(self) -> str | None:
        return self._request("GET", self.ig_user_id, fields="username").get("username")


def exchange_token(app_id: str, app_secret: str, api_version: str, token: str,
                   client: httpx.Client | None = None) -> TokenInfo:
    """Facebook Login: swap a user token for a long-lived one. Calling it again with a
    still-valid long-lived token returns a fresh one, which is how the token is refreshed."""
    http = client or httpx.Client(timeout=30)
    try:
        resp = http.get(f"{GRAPH}/{api_version}/oauth/access_token", params={
            "grant_type": "fb_exchange_token", "client_id": app_id, "client_secret": app_secret,
            "fb_exchange_token": token,
        })
        body = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise InstagramError(f"could not reach Instagram ({type(exc).__name__})") from None
    if "error" in body:
        err = body["error"]
        raise InstagramError(str(err.get("message", "unknown error")), err.get("code"), err.get("error_subcode"))
    expires_in = body.get("expires_in")
    return TokenInfo(access_token=body["access_token"], expires_at=time.time() + int(expires_in) if expires_in else None)
