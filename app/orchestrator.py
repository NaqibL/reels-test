"""Job state machine. Decides which transitions are legal and records each one."""
from __future__ import annotations

import logging
from enum import StrEnum
from typing import Any

from .db import Database

log = logging.getLogger(__name__)

OPEN_JOB_KEY = "open_job_id"


class JobState(StrEnum):
    COLLECTING = "collecting"
    ANALYSING = "analysing"
    PLANNING = "planning"
    RENDERING_PREVIEW = "rendering_preview"
    AWAITING_REVIEW = "awaiting_review"
    RENDERING_FINAL = "rendering_final"
    AWAITING_DELIVERY = "awaiting_delivery"
    PUBLISHING = "publishing"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


S = JobState
TERMINAL = {S.DONE, S.CANCELLED}
FORWARD: dict[JobState, set[JobState]] = {
    S.COLLECTING: {S.ANALYSING},
    S.ANALYSING: {S.PLANNING},
    S.PLANNING: {S.RENDERING_PREVIEW},
    S.RENDERING_PREVIEW: {S.AWAITING_REVIEW},
    # Revise goes back to planning; Approve goes on to the final render.
    S.AWAITING_REVIEW: {S.PLANNING, S.RENDERING_FINAL},
    S.RENDERING_FINAL: {S.AWAITING_DELIVERY},
    S.AWAITING_DELIVERY: {S.PUBLISHING, S.DONE},
    S.PUBLISHING: {S.DONE, S.AWAITING_DELIVERY},
    S.DONE: set(),
    S.CANCELLED: set(),
    # A failed job can retry the stage that failed.
    S.FAILED: {S.ANALYSING, S.PLANNING, S.RENDERING_PREVIEW, S.RENDERING_FINAL, S.AWAITING_DELIVERY},
}


class InvalidTransition(Exception):
    pass


def can_transition(current: JobState, new: JobState) -> bool:
    if current in TERMINAL:
        return False
    if new in (S.FAILED, S.CANCELLED):
        return True
    return new in FORWARD[current]


class Orchestrator:
    def __init__(self, db: Database) -> None:
        self.db = db

    def open_job(self) -> dict[str, Any] | None:
        """The job the owner is currently working on, if any."""
        raw = self.db.get_setting(OPEN_JOB_KEY)
        if raw is None:
            return None
        job = self.db.get_job(int(raw))
        if job is None or JobState(job["state"]) in TERMINAL:
            self.db.delete_setting(OPEN_JOB_KEY)
            return None
        return job

    def start_job(self, format: str = "reel") -> dict[str, Any]:
        job_id = self.db.create_job(S.COLLECTING, format)
        self.db.set_setting(OPEN_JOB_KEY, str(job_id))
        log.info("job %s: created in %s", job_id, S.COLLECTING)
        job = self.db.get_job(job_id)
        assert job is not None
        return job

    def transition(self, job_id: int, new: JobState, *, failed_stage: str | None = None, error: str | None = None) -> None:
        job = self.db.get_job(job_id)
        if job is None:
            raise InvalidTransition(f"job {job_id} does not exist")
        current = JobState(job["state"])
        if not can_transition(current, new):
            raise InvalidTransition(f"job {job_id}: {current} -> {new} is not allowed")
        if new is S.FAILED:
            self.db.update_job(job_id, state=new, failed_stage=failed_stage or current, error=error)
        else:
            self.db.update_job(job_id, state=new, failed_stage=None, error=None)
        log.info("job %s: %s -> %s", job_id, current, new)
        if new in TERMINAL and self.db.get_setting(OPEN_JOB_KEY) == str(job_id):
            self.db.delete_setting(OPEN_JOB_KEY)

    def add_to_brief(self, job_id: int, text: str) -> None:
        job = self.db.get_job(job_id)
        assert job is not None
        brief = f'{job["brief"]}\n{text}'.strip()
        self.db.update_job(job_id, brief=brief)
