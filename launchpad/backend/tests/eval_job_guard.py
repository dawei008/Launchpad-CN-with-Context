"""Every evaluation run and in-process evaluation job ends with the test that started it.

The hub starts a run on a thread of its run queue (``evaluation/queue.EvalRunQueue``), and
``evaluation/executor.InProcessExecutor`` runs the worker's own dispatcher on a daemon thread
named ``eval-job-<job id>``. A test may return while either is still going — it asserted on
the 201, or on something the job wrote early — and the thread then runs on into the next
tests: with the stand-ins of ITS test gone (monkeypatch has put the real functions back
under it) and in a pytest worker that is by then busy with somebody else's test.
Such threads wait for telemetry the stand-in logs never have and grow their
worker past 6 GB each; the kernel kills the worker and an unrelated test is charged.

``watch`` records every run a test queues and every job it submits; ``JobWatch.settle`` waits
for them and answers what did not end. ``tests/conftest.py`` does both for every test: the
watch is an autouse fixture, and the wait comes right after the test function returns —
before any fixture is torn down, so the run ends in the world its test built (a fixture that
has already cleared the settings cache, while the sign-in environment is still patched, would
have a late run cache "sign-in on" for the tests that follow).
"""

from __future__ import annotations

import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any

from app.evaluation.executor import InProcessExecutor
from app.evaluation.queue import EvalRunQueue

# How long the runs and jobs of a test get to end by themselves once the test has returned
# (a job of the hermetic suite takes well under a second), and a job to stop once it was
# asked to.
SETTLE_S = 30.0
STOP_S = 5.0


def _where(thread: threading.Thread) -> str:
    frame = sys._current_frames().get(thread.ident or 0)
    if frame is None:
        return "nowhere (it ended meanwhile)"
    calls = traceback.extract_stack(frame)[-3:]
    return " < ".join(f"{Path(c.filename).name}:{c.lineno} {c.name}" for c in reversed(calls))


class JobWatch:
    """The evaluation runs one test queued and the in-process jobs it submitted."""

    def __init__(self, settle_s: float = SETTLE_S, stop_s: float = STOP_S) -> None:
        self.settle_s, self.stop_s = settle_s, stop_s
        self.runs: list[tuple[EvalRunQueue, str]] = []
        self.started: list[tuple[InProcessExecutor, str, threading.Thread]] = []

    def queued(self, queue: EvalRunQueue, run_id: str) -> None:
        self.runs.append((queue, run_id))

    def submitted(self, executor: InProcessExecutor, job_id: str) -> None:
        known = {id(thread) for _executor, _job_id, thread in self.started}
        self.started.extend(
            (executor, job_id, thread) for thread in threading.enumerate()
            if thread.name == f"eval-job-{job_id}" and id(thread) not in known)

    def settle(self) -> list[str]:
        """Wait for every run to leave its queue — a run submits its jobs from the queue's
        thread, possibly after the test returned — and then for every job to end. One
        sentence per run or job that had not ended after ``settle_s``; such a job is asked
        to stop (its cancel marker) so that it does not run on into later tests, and the
        sentence says whether it did."""
        settle_s, stop_s = self.settle_s, self.stop_s
        deadline = time.monotonic() + settle_s
        runs, self.runs = self.runs, []
        while True:
            runs = [(queue, run_id) for queue, run_id in runs
                    if queue.position(run_id) is not None]
            if not runs or time.monotonic() >= deadline:
                break
            time.sleep(0.01)
        problems = [
            f"the evaluation run {run_id} was still "
            f"{'running' if queue.position(run_id) == 0 else 'queued'} {settle_s:g} s after "
            "its test returned"
            for queue, run_id in runs]
        started, self.started = self.started, []
        late: list[tuple[str, threading.Thread, str]] = []
        for executor, job_id, thread in started:
            thread.join(max(0.0, deadline - time.monotonic()))
            if thread.is_alive():
                where = _where(thread)
                executor.cancel(None, job_id)
                late.append((job_id, thread, where))
        stop_by = time.monotonic() + stop_s
        for _job_id, thread, where in late:
            thread.join(max(0.0, stop_by - time.monotonic()))
            outcome = ("it is STILL running: nothing in it looks at the cancel marker"
                       if thread.is_alive() else "it stopped when it was asked to")
            problems.append(
                f"the in-process evaluation job {thread.name} was still running {settle_s:g} s "
                f"after its test returned, in {where}; {outcome}")
        return problems


def watch(monkeypatch: Any) -> JobWatch:
    """Record every run queued on any ``EvalRunQueue`` and every job submitted to any
    ``InProcessExecutor`` until ``monkeypatch`` undoes."""
    jobs = JobWatch()
    queue_run = EvalRunQueue.submit
    submit_job = InProcessExecutor.submit

    def queued(self: EvalRunQueue, run_id: str, fn: Any) -> int:
        position = queue_run(self, run_id, fn)
        jobs.queued(self, run_id)
        return position

    def submitted(self: InProcessExecutor, ws: Any, job: Any) -> str:
        job_id = submit_job(self, ws, job)
        jobs.submitted(self, job_id)
        return job_id

    monkeypatch.setattr(EvalRunQueue, "submit", queued)
    monkeypatch.setattr(InProcessExecutor, "submit", submitted)
    return jobs
