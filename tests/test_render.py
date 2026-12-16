"""Milestone 2: the renderer turns the fixture spec into a compliant file."""
from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from app.render import build
from app.render.build import frame_plan, local_asset
from app.render.probe import keyframe_times, probe_video
from app.spec import EditSpec
from tests.conftest import FIXTURES

ASSETS = {"a1": "clip_landscape.mp4", "a2": "clip_portrait.mp4", "a3": "photo.jpg"}
ASSET_ARGS = [arg for aid, name in ASSETS.items() for arg in ("--asset", f"{aid}={FIXTURES / name}")]
SPEC = FIXTURES / "spec_basic.json"


def streams(path: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
        check=True, capture_output=True, text=True,
    ).stdout
    data = json.loads(out)
    by_type = {s["codec_type"]: s for s in data["streams"]}
    return {"video": by_type.get("video"), "audio": by_type.get("audio"), "duration": float(data["format"]["duration"])}


@pytest.fixture(scope="module")
def final(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("render") / "final.mp4"
    assert build.main([str(SPEC), *ASSET_ARGS, "-o", str(out)]) == 0
    return out


def test_final_meets_the_output_spec(final):
    s = streams(final)
    v, a = s["video"], s["audio"]
    assert (v["width"], v["height"]) == (1080, 1920)
    assert v["avg_frame_rate"] == "30/1"
    assert (v["codec_name"], v["profile"], v["pix_fmt"]) == ("h264", "High", "yuv420p")
    assert a is not None and (a["codec_name"], a["sample_rate"], a["channels"]) == ("aac", "48000", 2)
    expected = EditSpec.model_validate_json(SPEC.read_text()).total_duration
    assert abs(s["duration"] - expected) <= 0.1
    assert b"moov" in final.read_bytes()[:4096]  # faststart: index before the media


def test_render_is_deterministic(final, tmp_path):
    again = tmp_path / "again.mp4"
    assert build.main([str(SPEC), *ASSET_ARGS, "-o", str(again)]) == 0
    assert hashlib.sha256(again.read_bytes()).digest() == hashlib.sha256(final.read_bytes()).digest()


def test_preview_is_small_and_mixes_the_track(tmp_path):
    spec = json.loads(SPEC.read_text())
    spec["audio"] = {"mode": "instagram_audio", "favourite_id": 1, "audio_volume": 100, "video_volume": 0,
                     "sync_to_beats": False}
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(spec))
    out = tmp_path / "preview.mp4"
    music = str(FIXTURES / "music_120bpm.mp3")
    assert build.main([str(path), *ASSET_ARGS, "-o", str(out), "--preview", "--music", music]) == 0
    s = streams(out)
    assert (s["video"]["width"], s["video"]["height"]) == (540, 960)
    assert out.stat().st_size < 1_500_000
    loud = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-i", str(out), "-af", "volumedetect", "-vn",
                           "-f", "null", "-"], capture_output=True, text=True).stderr
    mean = float(loud.split("mean_volume:")[1].split("dB")[0])
    assert mean > -40  # the music stand-in is audible


def test_silent_spec_still_has_an_audio_track(tmp_path):
    spec = {"version": 1, "segments": [{"asset_id": "a3", "type": "image", "duration": 3.0, "motion": "zoom_out"}],
            "audio": {"mode": "silent"}}
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(spec))
    out = tmp_path / "silent.mp4"
    assert build.main([str(path), *ASSET_ARGS, "-o", str(out)]) == 0
    s = streams(out)
    assert s["audio"]["codec_name"] == "aac" and abs(s["duration"] - 3.0) <= 0.1


def test_invalid_spec_is_refused(tmp_path, capsys):
    spec = {"version": 1, "segments": [{"asset_id": "a1", "type": "video", "source_in": 0, "source_out": 99}]}
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(spec))
    assert build.main([str(path), *ASSET_ARGS, "-o", str(tmp_path / "x.mp4")]) == 2
    assert "past the end" in capsys.readouterr().err


def test_frame_plan_keeps_the_total_and_centres_crossfades():
    spec = EditSpec.model_validate_json(SPEC.read_text())
    plan = frame_plan(spec)
    assert plan.total == round(spec.total_duration * 30)
    assert plan.xfade == [False, True, True, False]
    assert (plan.tail[0], plan.head[1]) == (5, 4) and plan.head[3] == 0


def test_rotated_phone_video_is_reported_upright(tmp_path):
    src = tmp_path / "rotated.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-display_rotation", "90", "-i",
                    str(FIXTURES / "clip_landscape.mp4"), "-c", "copy", str(src)], check=True)
    info = probe_video(str(src))
    assert info.rotation in (90, 270) and (info.width, info.height) == (360, 640)
    assert local_asset("a", str(src)).info.has_audio


def test_keyframe_times_are_capped_at_twenty():
    assert keyframe_times(4.0) == [0.5, 1.5, 2.5, 3.5]
    long = keyframe_times(300.0)
    assert len(long) == 20 and long[0] == 7.5 and long[-1] < 300
