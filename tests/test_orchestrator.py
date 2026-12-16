from __future__ import annotations

import pytest

from app.db import Database
from app.orchestrator import InvalidTransition, JobState, Orchestrator, can_transition


def test_happy_path_is_allowed():
    order = [s for s in JobState if s not in (JobState.FAILED, JobState.CANCELLED)]
    assert all(can_transition(a, b) for a, b in zip(order, order[1:]))


def test_any_live_state_can_fail_or_cancel_but_terminal_states_are_final():
    for state in JobState:
        live = state not in (JobState.DONE, JobState.CANCELLED)
        assert can_transition(state, JobState.CANCELLED) is live
        assert can_transition(state, JobState.FAILED) is live


def test_failure_records_the_stage_and_illegal_moves_raise(tmp_path):
    orch = Orchestrator(Database(tmp_path / "t.db"))
    job = orch.start_job()
    with pytest.raises(InvalidTransition):
        orch.transition(job["id"], JobState.RENDERING_FINAL)
    orch.transition(job["id"], JobState.ANALYSING)
    orch.transition(job["id"], JobState.FAILED, error="ffprobe exploded")
    failed = orch.db.get_job(job["id"])
    assert (failed["failed_stage"], failed["error"]) == ("analysing", "ffprobe exploded")
    assert orch.open_job()["id"] == job["id"]  # still open, so it can be retried
    orch.transition(job["id"], JobState.ANALYSING)
    orch.transition(job["id"], JobState.CANCELLED)
    assert orch.open_job() is None
