"""Milestone 6: audio search, favourites, beat-synced edits, audio attached at publish."""
from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import pytest

from app.instagram import AudioMatch, InstagramError
from app.render import beats as beats_mod
from app.spec import BEAT_TOLERANCE_S, EditSpec, nearest_beat_error
from tests.conftest import FIXTURES
from tests.test_review_loop import start

LOCAL_SKILL = Path("/home/user/kajisho5/ffmpeg-skill")
if beats_mod.skill_dir() is None and LOCAL_SKILL.is_dir():
    os.environ["FFMPEG_SKILL_DIR"] = str(LOCAL_SKILL)
try:
    import librosa  # noqa: F401
    HAVE_LIBROSA = True
except ImportError:
    HAVE_LIBROSA = False
needs_beats = pytest.mark.skipif(beats_mod.skill_dir() is None and not HAVE_LIBROSA,
                                 reason="needs ffmpeg-skill (FFMPEG_SKILL_DIR) or librosa")

SONG = AudioMatch(audio_id="900", audio_type="music", title="Night Drive", artist="The Band", duration_ms=95000,
                  download_url="https://cdn.test/night-drive.m4a")
SOUND = AudioMatch(audio_id="901", audio_type="original_sound", title="Original audio", artist="rider")


def save_favourite(env, nickname: str = "gym", index: int = 1) -> None:
    env.ig.search_results = [SONG, SOUND]
    env.http = httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, content=(FIXTURES / "music_120bpm.mp3").read_bytes())))
    env.text("/audio night drive")
    env.text(f"/saveaudio {index} {nickname}")
    env.run_workers()


def test_audio_needs_instagram(env):
    env.text("/audio anything")
    assert "Instagram is not connected yet" in env.tg.sent[-1]


def test_search_lists_matches_with_previews_where_available(ig_env):
    env = ig_env
    env.ig.search_results = [SONG, SOUND]
    env.text("/audio night drive")
    assert env.tg.last("sendAudio") == {"chat_id": 111, "audio": SONG.download_url,
                                        "caption": "1. Night Drive - The Band (1:35)"}
    listing = env.tg.sent[-1]
    assert "1. Night Drive - The Band (1:35)\n2. Original audio - rider  [no preview]" in listing
    assert "/saveaudio" in listing


def test_search_with_no_results_points_to_the_manual_route(ig_env):
    ig_env.text("/audio zzzz")
    assert 'No audio found for "zzzz"' in ig_env.tg.sent[-1] and "add the audio in the Instagram app" in ig_env.tg.sent[-1]


def test_search_error_is_reported_in_plain_words(ig_env):
    ig_env.ig.fail_at = "search_audio"
    ig_env.ig.error = InstagramError("Application does not have permission for this action", 10)
    ig_env.text("/audio x")
    assert ig_env.tg.sent[-1] == "Instagram said: Application does not have permission for this action (code 10)"


@needs_beats
def test_favourite_persists_with_beats_measured_once(ig_env):
    env = ig_env
    save_favourite(env)
    favourite = env.db.list_favourites()[0]
    assert (favourite["nickname"], favourite["audio_id"], favourite["title"]) == ("gym", "900", "Night Drive")
    beats = json.loads(favourite["beat_times_json"])
    assert abs(favourite["tempo"] - 120) < 2 and len(beats) > 20 and beats[0] < 0.1  # measured from zero
    assert env.storage.size("audio/900.preview") > 1000
    assert '"gym" is ready: about 120 BPM' in env.tg.sent[-1]
    env.text("/audios")
    assert env.tg.sent[-1] == "gym: Night Drive - The Band (120 BPM)"


def test_audio_without_a_preview_is_saved_without_sync(ig_env):
    env = ig_env
    env.ig.search_results = [SONG, SOUND]
    env.text("/audio original")
    env.text("/saveaudio 2 lift line")
    assert "cannot be cut to the beat" in env.tg.sent[-1] and env.workers.queue == []
    env.text("/audios")
    assert env.tg.sent[-1] == "lift line: Original audio - rider (no beat sync)"
    env.text("/saveaudio 9 nope")
    assert "use a number from that list" in env.tg.sent[-1]


@needs_beats
def test_beat_synced_edit_from_brief_to_published_reel(ig_env):
    env = ig_env
    save_favourite(env)
    planner = start(env, brief="snowboard edit, use my gym track")
    planner.audio = {"mode": "instagram_audio", "favourite_id": 1, "audio_volume": 90, "video_volume": 10,
                     "sync_to_beats": True}
    planner.lengths = [2.04, 1.47, 2.0]  # close to beats; the planner's arithmetic is not exact
    assert env.run_workers() == ["analyse", "plan", "render"]

    # the favourite named in the brief was resolved, checked and given to the planner with its beats
    assert "get_audio" in env.ig.names()
    assert 'saved as "gym"' in planner.last_prompt and "Beat times in seconds from its start: 0.00, 0.50" in planner.last_prompt

    # every cut sits within 40 ms of a detected beat
    spec = EditSpec.model_validate_json(env.db.latest_spec(1)["spec_json"])
    beats = json.loads(env.db.list_favourites()[0]["beat_times_json"])
    cuts = spec.boundaries()[1:-1]
    assert len(cuts) == 2 and all(nearest_beat_error(t, beats) <= BEAT_TOLERANCE_S for t in cuts)

    # the preview mixes the stand-in track; the final file does not
    preview_payload = [p for s, p in env.workers.history if s == "render"][-1]
    assert preview_payload["music_key"] == "audio/900.preview"
    assert "Audio: Night Drive" in env.tg.last("sendVideo")["caption"]
    env.tap("Approve")
    env.run_workers()
    assert [p for s, p in env.workers.history if s == "render"][-1]["music_key"] is None

    # two taps, then the Reel is created with the audio attached by ID
    env.tap("Publish as Reel")
    confirmation = env.tg.sent[-1]
    assert "Audio: Night Drive by The Band" in confirmation and "Mix: track 90%, clip sound 10%" in confirmation
    assert "Check the first few posts by ear" in confirmation
    env.tap("Publish now")
    env.run_workers()
    _, _, audio = [args for name, args in env.ig.calls if name == "create_reel_container"][0]
    assert audio == {"audio_id": "900", "audio_volume": 90, "video_volume": 10}
    assert env.tg.sent[-1].startswith("Published: ")


@needs_beats
def test_withdrawn_audio_is_reported_and_planned_without(ig_env):
    env = ig_env
    save_favourite(env)
    env.ig.fail_at = "get_audio"
    env.ig.error = InstagramError("Object does not exist", 100)
    planner = start(env, brief="use my gym track")
    env.run_workers()
    assert any('"gym" is no longer available on Instagram' in t for t in env.tg.sent)
    assert "No Instagram track is chosen" in planner.last_prompt
    assert env.db.get_job(1)["state"] == "awaiting_review"
