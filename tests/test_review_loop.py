"""Milestone 4: media, /go, preview, a change request, a new preview, approval, final file."""
from __future__ import annotations

import json

from tests.helpers import ScriptedPlanner

MEDIA = ("clip_landscape.mp4", "clip_portrait.mp4", "photo.jpg")


def start(env, brief: str = "fast and fun") -> ScriptedPlanner:
    env.planner_client = ScriptedPlanner()
    env.add_fixture_assets(*MEDIA)
    env.text(brief)
    env.text("/go")
    return env.planner_client


def test_full_review_loop_from_telegram(env):
    planner = start(env)
    assert env.db.get_job(1)["state"] == "analysing"
    assert env.run_workers() == ["analyse", "plan", "render"]

    # analysis filled in the asset rows and made planner frames
    assets = env.db.list_assets(1)
    assert [(a["width"], a["height"]) for a in assets] == [(640, 360), (360, 640), (800, 600)]
    assert assets[0]["has_audio"] == 1 and assets[0]["duration"] == 4.0
    assert assets[2]["r2_key"].endswith("_upright.jpg")
    assert len(json.loads(assets[0]["keyframe_keys"])["frames"]) == 4
    assert "fast and fun" in planner.last_prompt

    # the preview arrives as a video with the three review buttons
    preview = env.tg.last("sendVideo")
    assert env.db.get_job(1)["state"] == "awaiting_review"
    assert "version 1" in preview["caption"] and "Strongest clip first." in preview["caption"]
    labels = [b["text"] for row in preview["reply_markup"]["inline_keyboard"] for b in row]
    assert labels == ["Approve", "Revise", "Cancel"]
    assert "jobs/1/renders/v1_preview.mp4" in env.storage.objects

    # a plain-language change request produces version 2 and a new preview
    env.tap("Revise")
    assert env.tg.sent[-1] == "Tell me what to change."
    env.text("make it shorter")
    assert env.run_workers() == ["plan", "render"]
    assert "make it shorter" in planner.last_prompt and "The current edit spec is" in planner.last_prompt
    assert "version 2" in env.tg.last("sendVideo")["caption"]
    rows = env.db._connect().execute("SELECT version, revision_request FROM specs ORDER BY version").fetchall()
    assert [tuple(r) for r in rows] == [(1, None), (2, "make it shorter")]  # version 1 is kept

    # approving that preview renders the final file, delivered as a document
    env.tap("Approve")
    assert env.run_workers() == ["render"]
    assert env.db.get_job(1)["state"] == "awaiting_delivery"
    assert env.tg.has_button("Send me the file") and not env.tg.has_button("Publish as Reel")
    env.tap("Send me the file")
    method, raw = env.tg.uploads[-1]
    assert method == "sendDocument" and b"edit_1_v2.mp4" in raw
    assert env.db.get_job(1)["state"] == "done"
    assert env.storage.size("jobs/1/renders/v2_final.mp4") > 10_000
    assert env.ig.calls == []


def test_approving_an_old_preview_is_refused(env):
    start(env)
    env.run_workers()
    old = env.tg.button("Approve")
    env.text("slower please")
    env.run_workers()
    env.tap(data=old)
    assert env.tg.last("answerCallbackQuery")["text"] == "That preview is out of date."
    assert env.db.get_job(1)["state"] == "awaiting_review" and env.workers.queue == []


def test_failed_stage_names_the_stage_and_can_be_retried(env):
    env.planner_client = ScriptedPlanner()
    env.text("/new")
    env.storage.put("jobs/1/source/broken.mp4", b"this is not a video")
    env.db.add_asset(1, "video", "jobs/1/source/broken.mp4", "broken.mp4", 19)
    env.text("/go")
    env.run_workers()
    job = env.db.get_job(1)
    assert (job["state"], job["failed_stage"]) == ("failed", "analysing")
    assert "Reading your files failed: could not read broken.mp4" in env.tg.sent[-1]

    env.storage.put("jobs/1/source/broken.mp4", open("tests/fixtures/clip_portrait.mp4", "rb").read())
    env.planner_client.lengths = [3.0]
    env.tap("Try again")
    assert env.run_workers() == ["analyse", "plan", "render"]
    assert env.db.get_job(1)["state"] == "awaiting_review"


def test_cancel_drops_work_already_in_flight(env):
    start(env)
    env.text("/cancel")
    assert env.run_workers() == ["analyse"]  # its result is ignored
    assert env.db.get_job(1)["state"] == "cancelled" and env.workers.queue == []


def test_planner_failure_surfaces_after_one_repair(env):
    planner = start(env)
    planner.lengths = [99.0]  # longer than any clip, on both attempts
    env.run_workers()
    job = env.db.get_job(1)
    assert (job["state"], job["failed_stage"]) == ("failed", "planning") and len(planner.requests) == 2
    assert "Planning the edit failed" in env.tg.sent[-1]


def test_go_needs_media_and_text_while_busy_is_not_a_revision(env):
    env.text("/new")
    env.text("/go")
    assert "at least one photo or clip" in env.tg.sent[-1]
    start(env)
    env.text("actually make it longer")
    assert "I will message you when it is done" in env.tg.sent[-1]
    assert env.db.get_job(1)["brief"] == "fast and fun"


def test_internal_routes_need_the_secret(env):
    assert env.client.post("/internal/event", json={}).status_code == 403
    assert env.client.post("/internal/cron").status_code == 403
    assert env.client.post("/internal/instagram-token", json={"token": "x" * 30}).status_code == 403
