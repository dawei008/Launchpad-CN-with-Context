"""A running run says how far it is.

"running" and a heartbeat time read the same in all three phases, and a three-item run can
sit for minutes with nothing that moves. The worker writes ``{done, total}`` into
``status.json`` with every phase; the poller mirrors it onto ``eval_runs.progress`` and the
run payload returns it while the run is active: the phase and how many sessions of that phase
are through.
"""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

import app.evaluation.service as svc
from app.evaluation.jobs import JobDone, JobSpec, JobStatus
from app.main import create_app
from tests.conftest import ws_ctx
from tests.evaluation.test_resume import get_run, make_run


def _tracked(job_id: str) -> svc._Tracked:
    return svc._Tracked(job=JobSpec(job_id=job_id, job_type="batch_eval", attempt=1,
                                    workspace={}, sink={}, spec={}), sessions=[])


class Executor:
    def __init__(self, statuses: dict[str, JobStatus | None]) -> None:
        self.statuses = statuses

    def status(self, ws: Any, job_id: str) -> JobStatus | None:
        return self.statuses.get(job_id)


def _status(phase: str, done: int, total: int) -> JobStatus:
    return JobStatus(phase=phase, progress={"done": done, "total": total, "message": "x"},
                     updated_at="2026-12-03T15:28:14+00:00")


def _payload(run_id: str) -> dict[str, Any]:
    with TestClient(create_app()) as client:
        res = client.get(f"/api/eval/runs/{run_id}")
        assert res.status_code == 200, res.text
        return res.json()


def test_the_run_says_its_phase_and_how_many_sessions_are_through():
    run_id = make_run(mode="evaluators", status="invoking")
    assert _payload(run_id)["progress"] is None  # nothing read yet
    executor = Executor({"j1": _status("invoking", 1, 3)})
    svc._mirror_phase(run_id, ws_ctx(), executor, [_tracked("j1")])
    assert _payload(run_id)["progress"] == {"phase": "invoking", "done": 1, "total": 3}
    executor.statuses["j1"] = _status("evaluating", 2, 3)
    svc._mirror_phase(run_id, ws_ctx(), executor, [_tracked("j1")])
    payload = _payload(run_id)
    assert payload["status"] == "evaluating"
    assert payload["progress"] == {"phase": "evaluating", "done": 2, "total": 3}


def test_several_jobs_count_together_in_the_slowest_phase():
    run_id = make_run(mode="evaluators", status="invoking")
    ahead = _tracked("j3")
    ahead.done = JobDone(state="COMPLETED")
    executor = Executor({"j1": _status("invoking", 1, 4), "j2": _status("invoking", 3, 4),
                         "j3": _status("evaluating", 4, 4),      # settled: not counted
                         "j4": _status("evaluating", 1, 2)})     # ahead of the slowest phase
    svc._mirror_phase(run_id, ws_ctx(), executor,
                      [_tracked("j1"), _tracked("j2"), ahead, _tracked("j4")])
    assert get_run(run_id).progress == {"phase": "invoking", "done": 4, "total": 8}


def test_a_status_without_counts_is_a_phase_without_numbers():
    run_id = make_run(mode="evaluators", status="invoking")
    executor = Executor({"j1": JobStatus(phase="waiting", progress={"message": "…"})})
    svc._mirror_phase(run_id, ws_ctx(), executor, [_tracked("j1")])
    assert _payload(run_id)["progress"] == {"phase": "waiting", "done": None, "total": None}


def test_a_run_that_is_over_reports_no_progress():
    run_id = make_run(mode="evaluators", status="evaluating")
    svc._mirror_phase(run_id, ws_ctx(), Executor({"j1": _status("evaluating", 2, 3)}),
                      [_tracked("j1")])
    assert _payload(run_id)["progress"] is not None
    svc._update(run_id, status="completed")
    assert _payload(run_id)["progress"] is None
