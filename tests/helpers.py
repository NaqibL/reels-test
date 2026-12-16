"""A scripted stand-in for the Anthropic client used by end-to-end tests."""
from __future__ import annotations

import json
import re
from types import SimpleNamespace
from typing import Any


class ScriptedPlanner:
    """Reads the asset list out of the prompt and answers with a simple valid edit."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.messages = SimpleNamespace(create=self.create)
        self.audio: dict[str, Any] | None = None
        self.lengths: list[float] | None = None

    def create(self, **kwargs: Any) -> Any:
        self.requests.append(kwargs)
        text = json.dumps(kwargs["messages"][0]["content"])
        videos = re.findall(r"Asset (a\d+): video", text)
        photos = re.findall(r"Asset (a\d+): photo", text)
        revision = "asked for this change" in text
        lengths = list(self.lengths or ([1.5, 1.5, 1.5] if revision else [2.0, 2.0, 2.0]))
        segments = []
        for asset_id in videos + photos:
            if not lengths:
                break
            length = lengths.pop(0)
            is_video = asset_id in videos
            segments.append({
                "asset_id": asset_id, "type": "video" if is_video else "image",
                "source_in": 0.5 if is_video else None, "source_out": 0.5 + length if is_video else None,
                "duration": None if is_video else length, "fit": "cover", "focus": {"x": 0.5, "y": 0.5},
                "keep_source_audio": False, "motion": "none" if is_video else "zoom_in",
                "transition_in": "cut",
            })
        answer = {
            "segments": segments,
            "captions": [{"text": "Powder day", "start": 0, "end": 1.5, "position": "top", "style": "title"}],
            "audio": self.audio or {"mode": "silent", "favourite_id": None, "audio_volume": 100, "video_volume": 0,
                                    "sync_to_beats": False},
            "notes": "Shorter cut." if revision else "Strongest clip first.",
            "post_caption": "First tracks in Niseko.",
        }
        return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=json.dumps(answer))])

    @property
    def last_prompt(self) -> str:
        return self.requests[-1]["messages"][0]["content"][-1]["text"]
