"""SQLite access. Five tables hold all state; the file lives on a Modal Volume.

`after_write` is called after every committed write so the caller can commit the
volume; `before_read` lets a container pick up another container's writes.
"""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    state TEXT NOT NULL,
    format TEXT NOT NULL DEFAULT 'reel',
    brief TEXT NOT NULL DEFAULT '',
    failed_stage TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS assets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id),
    kind TEXT NOT NULL CHECK (kind IN ('image', 'video')),
    r2_key TEXT NOT NULL UNIQUE,
    original_name TEXT,
    size_bytes INTEGER,
    duration REAL,
    width INTEGER,
    height INTEGER,
    has_audio INTEGER,
    keyframe_keys TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS specs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id),
    version INTEGER NOT NULL,
    spec_json TEXT NOT NULL,
    revision_request TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (job_id, version)
);
CREATE TABLE IF NOT EXISTS favourite_audios (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nickname TEXT NOT NULL UNIQUE,
    audio_id TEXT NOT NULL,
    audio_type TEXT NOT NULL,
    title TEXT,
    artist TEXT,
    tempo REAL,
    beat_times_json TEXT,
    checked_at TEXT
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    def __init__(
        self,
        path: str | Path,
        before_read: Callable[[], None] | None = None,
        after_write: Callable[[], None] | None = None,
    ) -> None:
        self.path = str(path)
        self._before_read = before_read
        self._after_write = after_write
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self._write() as conn:
            conn.executescript(SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        if self._before_read:
            self._before_read()
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            with conn:
                yield conn
        finally:
            conn.close()
        if self._after_write:
            self._after_write()

    # --- settings -------------------------------------------------------
    def get_setting(self, key: str) -> str | None:
        with self._read() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_setting(self, key: str, value: str) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def delete_setting(self, key: str) -> None:
        with self._write() as conn:
            conn.execute("DELETE FROM settings WHERE key = ?", (key,))

    def get_json(self, key: str) -> Any | None:
        raw = self.get_setting(key)
        return json.loads(raw) if raw is not None else None

    def set_json(self, key: str, value: Any) -> None:
        self.set_setting(key, json.dumps(value))

    # --- jobs -----------------------------------------------------------
    def create_job(self, state: str, format: str = "reel") -> int:
        ts = now()
        with self._write() as conn:
            cur = conn.execute(
                "INSERT INTO jobs (state, format, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (state, format, ts, ts),
            )
            return int(cur.lastrowid)

    def get_job(self, job_id: int) -> dict[str, Any] | None:
        with self._read() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return dict(row) if row else None

    def update_job(self, job_id: int, **fields: Any) -> None:
        allowed = {"state", "format", "brief", "failed_stage", "error"}
        if not fields or not set(fields) <= allowed:
            raise ValueError(f"cannot update job fields {sorted(set(fields) - allowed)}")
        fields["updated_at"] = now()
        assignments = ", ".join(f"{name} = ?" for name in fields)
        with self._write() as conn:
            conn.execute(f"UPDATE jobs SET {assignments} WHERE id = ?", (*fields.values(), job_id))

    # --- assets ---------------------------------------------------------
    def add_asset(
        self, job_id: int, kind: str, r2_key: str, original_name: str | None, size_bytes: int | None
    ) -> int:
        with self._write() as conn:
            cur = conn.execute(
                "INSERT INTO assets (job_id, kind, r2_key, original_name, size_bytes, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (job_id, kind, r2_key, original_name, size_bytes, now()),
            )
            return int(cur.lastrowid)

    def list_assets(self, job_id: int) -> list[dict[str, Any]]:
        with self._read() as conn:
            rows = conn.execute("SELECT * FROM assets WHERE job_id = ? ORDER BY id", (job_id,)).fetchall()
        return [dict(r) for r in rows]

    def update_asset(self, asset_id: int, **fields: Any) -> None:
        allowed = {"r2_key", "duration", "width", "height", "has_audio", "keyframe_keys"}
        if not fields or not set(fields) <= allowed:
            raise ValueError(f"cannot update asset fields {sorted(set(fields) - allowed)}")
        assignments = ", ".join(f"{name} = ?" for name in fields)
        with self._write() as conn:
            conn.execute(f"UPDATE assets SET {assignments} WHERE id = ?", (*fields.values(), asset_id))

    def jobs_finished_before(self, cutoff_iso: str) -> list[dict[str, Any]]:
        with self._read() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE state IN ('done', 'cancelled') AND updated_at < ? ORDER BY id",
                (cutoff_iso,),
            ).fetchall()
        return [dict(r) for r in rows]

    # --- specs ----------------------------------------------------------
    def add_spec(self, job_id: int, version: int, spec_json: str, revision_request: str | None) -> int:
        """Every version is kept; a revision adds a row and never overwrites one."""
        with self._write() as conn:
            cur = conn.execute(
                "INSERT INTO specs (job_id, version, spec_json, revision_request, created_at) VALUES (?, ?, ?, ?, ?)",
                (job_id, version, spec_json, revision_request, now()),
            )
            return int(cur.lastrowid)

    def latest_spec(self, job_id: int) -> dict[str, Any] | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT * FROM specs WHERE job_id = ? ORDER BY version DESC LIMIT 1", (job_id,)
            ).fetchone()
        return dict(row) if row else None

    # --- favourite audios -----------------------------------------------
    def add_favourite(self, nickname: str, audio_id: str, audio_type: str, title: str | None, artist: str | None) -> int:
        with self._write() as conn:
            cur = conn.execute(
                "INSERT INTO favourite_audios (nickname, audio_id, audio_type, title, artist, checked_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(nickname) DO UPDATE SET audio_id = excluded.audio_id, "
                "audio_type = excluded.audio_type, title = excluded.title, artist = excluded.artist, "
                "tempo = NULL, beat_times_json = NULL, checked_at = excluded.checked_at",
                (nickname, audio_id, audio_type, title, artist, now()),
            )
            row = conn.execute("SELECT id FROM favourite_audios WHERE nickname = ?", (nickname,)).fetchone()
            return int(row["id"]) if row else int(cur.lastrowid)

    def set_favourite_beats(self, favourite_id: int, tempo: float | None, beat_times_json: str | None) -> None:
        with self._write() as conn:
            conn.execute(
                "UPDATE favourite_audios SET tempo = ?, beat_times_json = ?, checked_at = ? WHERE id = ?",
                (tempo, beat_times_json, now(), favourite_id),
            )

    def get_favourite(self, favourite_id: int) -> dict[str, Any] | None:
        with self._read() as conn:
            row = conn.execute("SELECT * FROM favourite_audios WHERE id = ?", (favourite_id,)).fetchone()
        return dict(row) if row else None

    def list_favourites(self) -> list[dict[str, Any]]:
        with self._read() as conn:
            rows = conn.execute("SELECT * FROM favourite_audios ORDER BY nickname").fetchall()
        return [dict(r) for r in rows]
