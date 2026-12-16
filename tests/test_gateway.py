from __future__ import annotations

import logging
import re

from app.config import TELEGRAM_DOWNLOAD_LIMIT
from tests.conftest import FIXTURES, TOKEN


def upload_token(env) -> str:
    env.text("/upload")
    return re.search(r"/upload/(\S+)", env.tg.sent[-1]).group(1)


def test_owner_gets_a_reply(env):
    assert env.text("/start").status_code == 200
    assert "/upload" in env.tg.sent[-1]


def test_other_users_are_ignored_and_logged(env, caplog):
    with caplog.at_level(logging.WARNING):
        resp = env.text("/new", user=999)
    assert resp.status_code == 200
    assert env.tg.calls == []
    assert env.db.get_job(1) is None
    assert "ignored update" in caplog.text and "999" in caplog.text


def test_wrong_webhook_secret_is_rejected(env):
    assert env.text("/start", secret="nope").status_code == 403
    assert env.tg.calls == []


def test_photo_and_video_are_stored_with_a_job_row(env):
    photo = (FIXTURES / "photo.jpg").read_bytes()
    video = (FIXTURES / "clip_portrait.mp4").read_bytes()
    env.tg.add_file("P2", "media/P2.bin", photo)
    env.tg.add_file("V1", "media/V1.bin", video)

    env.send({"photo": [
        {"file_id": "P1", "width": 90, "height": 60, "file_size": 1000},
        {"file_id": "P2", "width": 800, "height": 600, "file_size": len(photo)},
    ], "caption": "first day at Niseko"})
    env.send({"video": {"file_id": "V1", "file_name": "run 1.mp4", "mime_type": "video/mp4", "file_size": len(video)}})

    job = env.db.get_job(1)
    assert job["state"] == "collecting" and job["brief"] == "first day at Niseko"
    assets = env.db.list_assets(1)
    assert [a["kind"] for a in assets] == ["image", "video"]
    assert all(a["r2_key"].startswith("jobs/1/source/") for a in assets)
    assert env.storage.objects[assets[0]["r2_key"]] == photo  # the largest photo size was taken
    assert env.storage.objects[assets[1]["r2_key"]] == video
    assert assets[1]["size_bytes"] == len(video) and assets[1]["r2_key"].endswith("_run_1.mp4")
    assert "2 file(s) so far" in env.tg.sent[-1]


def test_file_over_the_telegram_limit_points_to_upload(env):
    env.send({"video": {"file_id": "BIG", "mime_type": "video/mp4", "file_size": TELEGRAM_DOWNLOAD_LIMIT + 1}})
    assert "/upload" in env.tg.sent[-1]
    assert env.db.list_assets(1) == [] and env.storage.objects == {}


def test_non_media_document_is_refused(env):
    env.send({"document": {"file_id": "D", "file_name": "notes.pdf", "mime_type": "application/pdf"}})
    assert "only use photos and videos" in env.tg.sent[-1]
    assert env.db.get_job(1) is None


def test_text_while_collecting_is_added_to_the_brief(env):
    env.text("/new")
    env.text("fast cuts")
    env.text("use my gym track")
    assert env.db.get_job(1)["brief"] == "fast cuts\nuse my gym track"


def test_status_and_cancel(env):
    env.text("/new")
    env.text("/status")
    assert "collecting" in env.tg.sent[-1]
    env.text("/cancel")
    assert env.db.get_job(1)["state"] == "cancelled"
    env.text("/status")
    assert env.tg.sent[-1] == "No edit is open."


def test_new_does_not_replace_an_open_job(env):
    env.text("/new")
    env.text("/new")
    assert env.db.get_job(2) is None and "still open" in env.tg.sent[-1]


def test_redelivered_update_is_handled_once(env):
    update = {"update_id": 7, "message": {"from": {"id": 111}, "chat": {"id": 111}, "text": "/new"}}
    env.post_update(update)
    env.post_update(update)
    assert len(env.tg.sent) == 1


def test_upload_link_accepts_a_large_file(env):
    token = upload_token(env)
    assert env.client.get(f"/upload/{token}").status_code == 200

    size = TELEGRAM_DOWNLOAD_LIMIT * 10  # 200 MB, far over the bot download limit
    signed = env.client.post(
        f"/upload/{token}/sign", json={"name": "GX010042.MP4", "content_type": "video/mp4", "size": size}
    ).json()
    key = signed["url"].removeprefix("https://r2.test/").split("?")[0]
    assert key.startswith("jobs/1/source/")
    env.storage.objects[key] = b"x" * 1234  # the browser PUTs straight to R2

    assert env.client.post(f"/upload/{token}/complete").json() == {"added": 1}
    asset = env.db.list_assets(1)[0]
    assert (asset["kind"], asset["r2_key"], asset["original_name"]) == ("video", key, "GX010042.MP4")
    assert "Added 1 uploaded file" in env.tg.sent[-1]
    # single use
    assert env.client.get(f"/upload/{token}").status_code == 404
    assert env.client.post(f"/upload/{token}/complete").status_code == 404


def test_upload_link_expires_and_rejects_bad_input(env, monkeypatch):
    token = upload_token(env)
    bad_type = env.client.post(f"/upload/{token}/sign", json={"name": "a.pdf", "content_type": "application/pdf", "size": 5})
    assert bad_type.status_code == 400
    assert env.client.post(f"/upload/{token}/complete").status_code == 400  # nothing uploaded
    assert env.client.get("/upload/not-a-token").status_code == 404

    import app.gateway as gateway
    real = gateway.time.time
    monkeypatch.setattr(gateway.time, "time", lambda: real() + 31 * 60)
    assert env.client.get(f"/upload/{token}").status_code == 404


def test_token_never_appears_in_logs_or_replies(env, caplog):
    with caplog.at_level(logging.DEBUG):
        env.text("/start")
        env.send({"photo": [{"file_id": "MISSING", "width": 1, "height": 1}]})  # download fails
    assert TOKEN not in caplog.text
    assert all(TOKEN not in text for text in env.tg.sent)
    assert "Something went wrong" in env.tg.sent[-1]
