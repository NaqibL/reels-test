"""Beat detection: ffmpeg-skill first (pinned in the image), librosa as the fallback."""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path

from pydantic import BaseModel

log = logging.getLogger(__name__)

FFMPEG_SKILL_COMMIT = "041d3f3a8ef97c76a248ea68db72eff2271f3cf9"
DEFAULT_SKILL_DIR = "/opt/ffmpeg-skill"
MIN_CONFIDENCE = 0.5


class BeatGrid(BaseModel):
    tempo: float
    beats: list[float]  # seconds from the start of the track
    confidence: float | None = None
    method: str


def skill_dir() -> Path | None:
    path = Path(os.environ.get("FFMPEG_SKILL_DIR", DEFAULT_SKILL_DIR))
    return path if (path / "scripts" / "scenes.py").is_file() else None


def _ffmpeg_skill(audio: Path) -> BeatGrid | None:
    root = skill_dir()
    if root is None:
        return None
    try:
        proc = subprocess.run(
            [sys.executable, str(root / "scripts" / "scenes.py"), str(audio), "--beats", "--json"],
            check=True, capture_output=True, text=True, timeout=300,
        )
        data = json.loads(proc.stdout)
    except (subprocess.SubprocessError, ValueError) as exc:
        log.warning("ffmpeg-skill beat detection failed: %s", type(exc).__name__)
        return None
    grid = data.get("beat_grid") or {}
    beats = data.get("beats") or []
    confidence = grid.get("confidence")
    if not beats or not grid.get("usable", True) or (confidence is not None and confidence < MIN_CONFIDENCE):
        return None
    return BeatGrid(tempo=float(grid.get("tempo_bpm") or 0), beats=[round(float(b), 4) for b in beats],
                    confidence=confidence, method="ffmpeg-skill")


def _librosa(audio: Path) -> BeatGrid | None:
    try:
        import librosa
    except ImportError:
        return None
    try:
        samples, rate = librosa.load(str(audio), sr=22050, mono=True)
        tempo, frames = librosa.beat.beat_track(y=samples, sr=rate)
        beats = librosa.frames_to_time(frames, sr=rate)
    except Exception as exc:
        log.warning("librosa beat detection failed: %s", type(exc).__name__)
        return None
    if len(beats) < 4:
        return None
    tempo_value = float(tempo[0]) if hasattr(tempo, "__len__") else float(tempo)
    return BeatGrid(tempo=tempo_value, beats=[round(float(b), 4) for b in beats], method="librosa")


def detect_beats(audio: Path) -> BeatGrid | None:
    """Tempo and beat times measured from zero, or None when the track has no usable beat."""
    return _ffmpeg_skill(audio) or _librosa(audio)
