"""Milestone 3: the planner returns a valid spec and repairs an invalid one exactly once."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app.planner import Keyframe, FavouriteRef, PlanError, Planner, PlanRequest, snap_to_beats
from app.render.beats import BeatGrid
from app.spec import AssetInfo, EditSpec, validate_spec

ASSETS = [
    AssetInfo(id="a1", kind="video", width=640, height=360, duration=4.0, has_audio=True, fps=30),
    AssetInfo(id="a2", kind="video", width=360, height=640, duration=4.0, fps=30),
    AssetInfo(id="a3", kind="image", width=800, height=600),
]
KEYFRAMES = {
    "a1": [Keyframe(t=0.5, key="k/a1_0.jpg"), Keyframe(t=1.5, key="k/a1_1.jpg")],
    "a3": [Keyframe(key="k/a3.jpg")],
}


def segment(**kw):
    base = {"asset_id": "a1", "type": "video", "source_in": 0.0, "source_out": 2.0, "duration": None, "fit": "cover",
            "focus": {"x": 0.5, "y": 0.5}, "keep_source_audio": False, "motion": "none", "transition_in": "cut"}
    return {**base, **kw}


def answer(segments=None, audio=None) -> str:
    return json.dumps({
        "segments": segments or [segment(), segment(asset_id="a2", source_out=1.5),
                                 segment(asset_id="a3", type="image", source_in=None, source_out=None, duration=1.5)],
        "captions": [{"text": "Powder day", "start": 0, "end": 2, "position": "top", "style": "title"}],
        "audio": audio or {"mode": "silent", "favourite_id": None, "audio_volume": 100, "video_volume": 0,
                           "sync_to_beats": False},
        "notes": "Strongest clip first.", "post_caption": "First tracks.",
    })


class FakeClient:
    def __init__(self, *answers: str, stop_reason: str = "end_turn") -> None:
        self.answers = list(answers)
        self.requests: list[dict] = []
        self.stop_reason = stop_reason
        self.messages = SimpleNamespace(create=self.create)

    def create(self, **kwargs):
        self.requests.append(json.loads(json.dumps(kwargs)))
        text = self.answers[len(self.requests) - 1]
        return SimpleNamespace(stop_reason=self.stop_reason, content=[SimpleNamespace(type="text", text=text)])


def planner(client) -> Planner:
    return Planner(client, "test-model", lambda key: b"jpeg:" + key.encode())


def request(**kw) -> PlanRequest:
    return PlanRequest(**{"version": 1, "brief": "fast and fun", "assets": ASSETS, "keyframes": KEYFRAMES, **kw})


def test_valid_answer_becomes_a_spec_in_one_call():
    client = FakeClient(answer())
    spec = planner(client).plan(request())
    assert isinstance(spec, EditSpec) and spec.version == 1 and len(spec.segments) == 3
    assert len(client.requests) == 1
    sent = client.requests[0]
    assert sent["model"] == "test-model" and sent["output_config"]["format"]["type"] == "json_schema"
    blocks = sent["messages"][0]["content"]
    assert sum(b["type"] == "image" for b in blocks) == 3
    assert "fast and fun" in blocks[-1]["text"] and "a1 at 0.5 s" in json.dumps(blocks)


def test_invalid_answer_triggers_exactly_one_repair():
    bad = answer(segments=[segment(source_out=99.0)])
    client = FakeClient(bad, answer())
    spec = planner(client).plan(request())
    assert len(client.requests) == 2 and len(spec.segments) == 3
    repair = client.requests[1]["messages"]
    assert repair[1] == {"role": "assistant", "content": bad}
    assert "past the end of a1" in repair[2]["content"]


def test_still_invalid_after_repair_fails_the_stage():
    bad = answer(segments=[segment(asset_id="nope")])
    client = FakeClient(bad, bad, answer())
    with pytest.raises(PlanError, match="after one repair attempt"):
        planner(client).plan(request())
    assert len(client.requests) == 2


def test_malformed_json_and_refusals():
    client = FakeClient("{not json", answer())
    assert planner(client).plan(request()).segments
    assert "not valid JSON" in client.requests[1]["messages"][2]["content"]
    with pytest.raises(PlanError, match="declined"):
        planner(FakeClient(answer(), stop_reason="refusal")).plan(request())


def test_revision_sends_the_current_spec_and_the_request():
    client = FakeClient(answer())
    previous = json.loads(answer())
    spec = planner(client).plan(request(version=2, previous_spec=previous, revision_request="make it shorter"))
    text = client.requests[0]["messages"][0]["content"][-1]["text"]
    assert spec.version == 2 and "make it shorter" in text and "Strongest clip first." in text


def test_beats_are_given_and_near_misses_are_snapped():
    grid = BeatGrid(tempo=120, beats=[i * 0.5 for i in range(40)], method="test")
    audio = {"mode": "instagram_audio", "favourite_id": 4, "audio_volume": 100, "video_volume": 0, "sync_to_beats": True}
    # joins at 2.08 and 3.55: both near a beat, but outside the 40 ms tolerance
    segs = [segment(source_out=2.08), segment(asset_id="a2", source_out=1.47),
            segment(asset_id="a3", type="image", source_in=None, source_out=None, duration=1.5)]
    client = FakeClient(answer(segments=segs, audio=audio))
    spec = planner(client).plan(request(favourite=FavouriteRef(id=4, nickname="gym", title="Song"), beats=grid))
    assert len(client.requests) == 1
    assert spec.boundaries()[1:3] == [2.0, 3.5]
    assert "Beat times" in client.requests[0]["messages"][0]["content"][-1]["text"]


def test_join_far_from_a_beat_is_rejected():
    spec = EditSpec.model_validate({"version": 1, "segments": [segment(source_out=2.25), segment(asset_id="a2")],
                                    "audio": {"mode": "instagram_audio", "favourite_id": 1, "sync_to_beats": True}})
    beats = [i * 1.0 for i in range(20)]
    assets = {a.id: a for a in ASSETS}
    snap_to_beats(spec, assets, beats, reach=0.1)
    errors = validate_spec(spec, assets, beats=beats, favourite_ids={1})
    assert len(errors) == 1 and "250 ms from the nearest beat" in errors[0]
