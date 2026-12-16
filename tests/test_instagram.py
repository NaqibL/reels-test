"""Milestone 5: publishing with a two-tap confirmation, token refresh, error reporting.
Every Instagram call here goes to a fake; nothing can be published."""
from __future__ import annotations

import json
import time

import httpx
import pytest

from app.instagram import Instagram, InstagramError, exchange_token
from app.stages import PublishRequest, StageError, publish_stage
from tests.helpers import ScriptedPlanner
from tests.test_review_loop import start

TOKEN = "SECRET-IG-TOKEN"


def to_delivery(env) -> None:
    start(env)
    env.run_workers()
    env.tap("Approve")
    env.run_workers()
    assert env.db.get_job(1)["state"] == "awaiting_delivery"


# --- the bot ------------------------------------------------------------------
def test_reel_publishes_only_after_the_second_tap(ig_env):
    env = ig_env
    to_delivery(env)
    assert env.tg.has_button("Publish as Reel") and env.tg.has_button("Publish as Story")

    env.tap("Publish as Reel")
    confirmation = env.tg.sent[-1]
    assert "Caption: First tracks in Niseko." in confirmation and "Audio: none attached" in confirmation
    assert env.workers.queue == [] and env.ig.calls == []  # first tap publishes nothing

    env.text("Day one in Niseko")  # caption change while waiting
    env.tap("Publish as Reel")
    assert "Caption: Day one in Niseko" in env.tg.sent[-1]
    env.tap("Publish now")
    assert env.db.get_job(1)["state"] == "publishing"
    assert env.run_workers() == ["publish"]

    assert env.ig.names() == ["publishing_limit", "create_reel_container", "wait_for_container", "publish", "permalink"]
    url, caption, audio = env.ig.calls[1][1]
    assert url == "https://r2.test/jobs/1/renders/v1_final.mp4?sig=get" and caption == "Day one in Niseko" and audio is None
    assert env.tg.sent[-1] == "Published: https://www.instagram.com/reel/TEST/"
    assert env.db.get_job(1)["state"] == "done"


def test_story_uses_the_story_container(ig_env):
    env = ig_env
    to_delivery(env)
    env.tap("Publish as Story")
    assert "Stories cannot carry a caption" in env.tg.sent[-1]
    env.tap("Publish now")
    env.run_workers()
    assert "create_story_container" in env.ig.names() and "create_reel_container" not in env.ig.names()


def test_publish_error_is_reported_and_never_retried(ig_env):
    env = ig_env
    to_delivery(env)
    env.ig.fail_at = "publish"
    env.tap("Publish as Reel")
    env.tap("Publish now")
    env.run_workers()
    assert env.ig.names().count("publish") == 1 and env.workers.queue == []
    report = env.tg.sent[-2]
    assert "Instagram said: Something broke (code 2207026)" in report and "check Instagram before trying again" in report
    assert "Nothing was retried" in report
    assert env.db.get_job(1)["state"] == "awaiting_delivery"  # the owner decides what happens next
    assert env.tg.has_button("Send me the file")


def test_rate_limit_stops_before_a_container_is_made(ig_env):
    env = ig_env
    to_delivery(env)
    env.ig.limit = (50, 50)
    env.tap("Publish as Reel")
    env.tap("Publish now")
    env.run_workers()
    assert env.ig.names() == ["publishing_limit"]
    assert "publishing limit is reached (50 of 50" in env.tg.sent[-2]


def test_stale_confirmation_cannot_publish(ig_env):
    env = ig_env
    to_delivery(env)
    env.tap(data="confirm:1:reel:7")
    assert env.tg.last("answerCallbackQuery")["text"] == "That confirmation is out of date."
    assert env.workers.queue == []


def test_token_is_exchanged_stored_and_never_echoed(ig_env):
    env = ig_env
    headers = {"X-Internal-Secret": __import__("app.gateway", fromlist=["x"]).internal_secret("hook-secret")}
    resp = env.client.post("/internal/instagram-token", json={"token": "short-lived-user-token-123456"}, headers=headers)
    assert resp.status_code == 200 and resp.json()["username"] == "owner_account"
    assert env.exchanged == ["short-lived-user-token-123456"]
    assert env.db.get_setting("ig_token") == "renewed-1"
    assert "Instagram connected as @owner_account" in env.tg.sent[-1]
    assert all("renewed-1" not in t and "short-lived" not in t for t in env.tg.sent)


def test_scheduled_refresh_runs_when_due_and_alerts_on_failure(ig_env):
    env = ig_env
    headers = {"X-Internal-Secret": __import__("app.gateway", fromlist=["x"]).internal_secret("hook-secret")}
    env.db.set_setting("ig_token_expires_at", str(time.time() + 40 * 86400))
    assert env.client.post("/internal/cron", headers=headers).json()["token"] == "not due"

    env.db.set_setting("ig_token_expires_at", str(time.time() + 10 * 86400))
    assert env.client.post("/internal/cron", headers=headers).json()["token"] == "refreshed"
    assert env.db.get_setting("ig_token") == "renewed-1"

    env.exchange_error = InstagramError("Error validating access token: session has expired", 190)
    assert env.client.post("/internal/cron?force_refresh=1", headers=headers).json()["token"] == "failed"
    alert = env.tg.sent[-1]
    assert "could not renew the Instagram token" in alert and "(code 190)" in alert and "session has expired" in alert


def test_week_old_media_is_deleted_but_specs_stay(env):
    start(env)
    env.run_workers()
    env.tap("Approve")
    env.run_workers()
    env.tap("Send me the file")
    env.db._connect().execute("UPDATE jobs SET updated_at = '2020-01-01T00:00:00+00:00'").connection.commit()
    headers = {"X-Internal-Secret": __import__("app.gateway", fromlist=["x"]).internal_secret("hook-secret")}
    assert env.client.post("/internal/cron", headers=headers).json()["removed"] > 0
    assert env.storage.list_keys("jobs/1/") == ["jobs/1/renders/v1_final.mp4"]
    assert env.db.latest_spec(1) is not None and env.db.get_job(1)["state"] == "done"


# --- the Graph API client ----------------------------------------------------------
def graph(handler) -> Instagram:
    return Instagram(TOKEN, "178", "v99.0", httpx.Client(transport=httpx.MockTransport(handler)))


def test_audio_search_merges_both_types_and_sends_the_documented_parameters():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        seen.append((request.url.path, params))
        if params["audio_type"] == "music":
            return httpx.Response(200, json={"data": [{"audio_id": "1", "title": "Song", "display_artist": "Band",
                                                        "duration_in_ms": 30000, "download_url": "https://cdn/x.m4a"}]})
        return httpx.Response(200, json={"data": [{"audio_id": "2", "title": "Original", "ig_username": "rider",
                                                    "download_url": None}]})

    matches = graph(handler).search_audio("song")
    assert [(m.audio_id, m.audio_type, m.artist) for m in matches] == [("1", "music", "Band"), ("2", "original_sound", "rider")]
    assert seen[0][0] == "/v99.0/ig_audio"
    assert seen[0][1] == {"audio_type": "music", "user_id": "178", "search_query": "song", "access_token": TOKEN}


def test_reel_container_carries_the_audio_configuration():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(path=request.url.path, body=dict(httpx.QueryParams(request.content.decode())))
        return httpx.Response(200, json={"id": "c1"})

    audio = {"audio_id": "1", "audio_volume": 100, "video_volume": 20}
    assert graph(handler).create_reel_container("https://r2/x.mp4", "hello", audio) == "c1"
    assert seen["path"] == "/v99.0/178/media"
    assert seen["body"]["media_type"] == "REELS" and seen["body"]["video_url"] == "https://r2/x.mp4"
    assert json.loads(seen["body"]["audio_configuration"]) == audio


def test_container_is_polled_until_finished_or_error():
    codes = iter(["IN_PROGRESS", "IN_PROGRESS", "FINISHED"])
    waits = []
    ig = graph(lambda r: httpx.Response(200, json={"status_code": next(codes)}))
    ig.wait_for_container("c1", sleep=waits.append)
    assert waits == [5, 5]
    with pytest.raises(InstagramError, match="could not process the video"):
        graph(lambda r: httpx.Response(200, json={"status_code": "ERROR", "status": "bad codec"})).wait_for_container("c1")
    never = graph(lambda r: httpx.Response(200, json={"status_code": "IN_PROGRESS"}))
    with pytest.raises(InstagramError, match="after 5 minutes"):
        never.wait_for_container("c1", sleep=waits.append)
    assert len(waits) == 2 + 60


def test_errors_carry_metas_message_and_code_but_never_the_token():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"message": "Invalid OAuth access token.", "code": 190}})

    with pytest.raises(InstagramError) as info:
        graph(handler).publishing_limit()
    assert info.value.is_auth and "(code 190)" in info.value.plain() and TOKEN not in info.value.plain()

    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed for {request.url}")

    with pytest.raises(InstagramError) as info:
        graph(broken).publishing_limit()
    assert TOKEN not in str(info.value) and info.value.__cause__ is None


def test_token_exchange_uses_the_long_lived_grant():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params), path=request.url.path)
        return httpx.Response(200, json={"access_token": "LONG", "expires_in": 5184000})

    info = exchange_token("app", "shh", "v99.0", "short", httpx.Client(transport=httpx.MockTransport(handler)))
    assert seen["path"] == "/v99.0/oauth/access_token" and seen["grant_type"] == "fb_exchange_token"
    assert (seen["client_id"], seen["client_secret"], seen["fb_exchange_token"]) == ("app", "shh", "short")
    assert info.access_token == "LONG" and info.expires_at > time.time() + 59 * 86400


def test_publish_stage_reports_a_plain_error(tmp_path):
    from tests.conftest import FakeInstagram, FakeStorage

    ig = FakeInstagram()
    ig.fail_at = "create_reel_container"
    req = PublishRequest(job_id=1, kind="reel", key="k.mp4", token="t", ig_user_id="1", api_version="v1")
    with pytest.raises(StageError, match=r"Instagram said: Something broke \(code 2207026\)$"):
        publish_stage(req, FakeStorage(tmp_path), client=ig)
    assert "publish" not in ig.names()
