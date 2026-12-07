"""An in-process evaluation job ends with the test that submitted it, and a wait of the stub
worker ends by the worker's own clock.

A test that returns while its run is in flight would leave the job's thread running. With
the test over, monkeypatch has put the real ``wait_for_evaluation_telemetry`` back under it;
were the stub worker's sleep a no-op beside the real clock, the wait (120 s and more) would
be a busy loop, and a logs stand-in that kept the arguments of every poll would grow the
pytest worker by gigabytes until it is killed — a failure charged to the test that happens
to be running there.

Every stand-in below is finite: a wait that spins raises after a fixed number of polls
instead of running on.
"""

import threading
import time
from types import SimpleNamespace

import pytest

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.evaluation import executor as ex
from app.evaluation import jobs, telemetry
from app.evaluation.models import EvalDataset
from app.evaluation.queue import EvalRunQueue
from app.services.strands_eval import jobs_batch
from tests import conftest, eval_job_guard
from tests.evaluation.fakes import FakeJudge
from tests.evaluation.test_runs_flow import GROUP, make_agent, stub_environment

WAIT_S = 180  # the console's default readiness wait
POLL_S = 5.0  # wait_for_evaluation_telemetry's default poll


class NeverReady:
    """A Logs client whose session never has telemetry. It answers ``limit`` polls and then
    fails the test: a wait that asks more often than that is spinning."""

    def __init__(self, limit: int) -> None:
        self.limit, self.asked = limit, 0

    def filter_log_events(self, **_kwargs):
        self.asked += 1
        assert self.asked <= self.limit, f"the wait asked {self.asked} times: it is spinning"
        return {"events": []}


def test_a_wait_of_the_stub_worker_ends_after_the_polls_a_real_host_would_make(monkeypatch):
    """Telemetry that never arrives: the worker asks once per poll interval until the wait
    and its grace are over, then reports the session — on the stub worker's clock exactly as
    on a real host's, and in no time at all."""
    env, _calls = stub_environment(monkeypatch)
    # what a job thread finds once its test is over: the real wait, the stand-in logs
    monkeypatch.setattr(jobs_batch, "wait_for_evaluation_telemetry",
                        telemetry.wait_for_evaluation_telemetry)
    window_s = WAIT_S + jobs_batch.TELEMETRY_READY_GRACE_SECONDS
    polls = int(window_s / POLL_S) + 1
    logs = NeverReady(limit=polls)
    env.worker_env.logs_client = logs
    sink = SimpleNamespace(cancelled=lambda: False)
    began = time.monotonic()

    with pytest.raises(telemetry.TelemetryReadinessTimeout, match="root span is missing"):
        jobs_batch._wait_for_spans(env.worker_env, sink, {"seconds": WAIT_S}, "s" * 40,
                                   0, groups=[GROUP])

    assert polls // 2 < logs.asked <= polls  # the whole window, one poll per interval
    assert time.monotonic() - began < 30  # 300 s of waiting, skipped


def _job(job_id: str) -> jobs.JobSpec:
    return jobs.JobSpec(job_id=job_id, job_type="insights",
                        workspace={"account_id": "1", "region": "cn-northwest-1"},
                        sink={"bucket": "b", "prefix": jobs.job_prefix(job_id, 1)}, spec={})


def test_every_test_watches_the_jobs_it_submits(evaluation_job_watch, workspace):
    """The autouse fixture sees a job submitted to any in-process executor."""
    release = threading.Event()
    executor = ex.InProcessExecutor(ex.MemoryStore(), runner=lambda job, sink: release.wait(10))
    executor.submit(workspace, _job("watched"))
    try:
        ((seen, job_id, thread),) = evaluation_job_watch.started
        assert seen is executor and job_id == "watched"
        assert thread.name == "eval-job-watched" and thread.is_alive()
    finally:
        release.set()


def test_a_job_that_ends_by_itself_is_waited_for(monkeypatch, workspace):
    watch = eval_job_guard.watch(monkeypatch)
    executor = ex.InProcessExecutor(ex.MemoryStore(), runner=lambda job, sink: time.sleep(0.3))
    executor.submit(workspace, _job("brief"))
    ((_executor, _job_id, thread),) = watch.started

    assert watch.settle() == []

    assert not thread.is_alive()
    assert executor.done(workspace, "brief").state == "COMPLETED"


def _lingers(job, sink):
    for _ in range(3000):  # 30 s at most
        if sink.cancelled():
            sink.finish("STOPPED")
            return
        time.sleep(0.01)


def test_a_job_that_runs_on_is_asked_to_stop_and_named(monkeypatch, workspace):
    watch = eval_job_guard.watch(monkeypatch)
    watch.settle_s = 0.2
    executor = ex.InProcessExecutor(ex.MemoryStore(), runner=_lingers)
    executor.submit(workspace, _job("lingering"))
    ((_executor, _job_id, thread),) = watch.started

    (problem,) = watch.settle()

    assert "eval-job-lingering was still running 0.2 s after its test returned" in problem
    assert "_lingers" in problem  # where the thread was
    assert problem.endswith("it stopped when it was asked to")
    assert not thread.is_alive()
    assert executor.done(workspace, "lingering").state == "STOPPED"


def test_a_job_that_does_not_stop_is_said_to_be_still_running(monkeypatch, workspace):
    release = threading.Event()
    watch = eval_job_guard.watch(monkeypatch)
    watch.settle_s = watch.stop_s = 0.1
    executor = ex.InProcessExecutor(ex.MemoryStore(), runner=lambda job, sink: release.wait(30))
    executor.submit(workspace, _job("deaf"))
    try:
        (problem,) = watch.settle()
        assert "eval-job-deaf" in problem and "it is STILL running" in problem
    finally:
        release.set()
        assert executor.wait("deaf", timeout_s=10)


def test_a_run_that_stays_in_its_queue_is_named(monkeypatch):
    release = threading.Event()
    watch = eval_job_guard.watch(monkeypatch)
    watch.settle_s = 0.1
    queue = EvalRunQueue(max_concurrency=1)
    queue.submit("run-held", lambda: release.wait(30))
    queue.submit("run-behind", lambda: None)
    try:
        assert watch.settle() == [
            "the evaluation run run-held was still running 0.1 s after its test returned",
            "the evaluation run run-behind was still queued 0.1 s after its test returned"]
    finally:
        release.set()


class _Outcome:
    def __init__(self, excinfo=None) -> None:
        self.excinfo, self.forced = excinfo, None

    def force_exception(self, exc) -> None:
        self.forced = exc


def _after_the_test(watch, outcome) -> None:
    """Drive the suite's ``pytest_runtest_call`` wrapper past its ``yield``, as pytest does
    once the test function has returned."""
    hook = conftest.pytest_runtest_call(SimpleNamespace(funcargs={"evaluation_job_watch": watch}))
    next(hook)
    with pytest.raises(StopIteration):
        hook.send(outcome)


def test_the_test_whose_job_runs_on_is_the_one_that_fails(monkeypatch, workspace):
    """The wait comes right after the test function, and what did not end fails THAT test."""
    watch = eval_job_guard.watch(monkeypatch)
    watch.settle_s = 0.2
    executor = ex.InProcessExecutor(ex.MemoryStore(), runner=_lingers)
    executor.submit(workspace, _job("late"))
    outcome = _Outcome()

    _after_the_test(watch, outcome)

    assert isinstance(outcome.forced, pytest.fail.Exception)
    assert "eval-job-late was still running" in str(outcome.forced)
    assert executor.wait("late", timeout_s=0)  # and it was stopped, not left to run on


def test_a_test_that_already_failed_keeps_its_own_failure(monkeypatch, workspace):
    watch = eval_job_guard.watch(monkeypatch)
    watch.settle_s = 0.2
    executor = ex.InProcessExecutor(ex.MemoryStore(), runner=_lingers)
    executor.submit(workspace, _job("after-a-failure"))
    outcome = _Outcome(excinfo=("the test's own failure",))

    _after_the_test(watch, outcome)

    assert outcome.forced is None
    assert executor.wait("after-a-failure", timeout_s=0)  # still settled


def test_a_run_nobody_waited_for_has_ended_when_its_test_is_settled(
        client, monkeypatch, evaluation_job_watch):
    """A test that starts a run, asserts on the 201 and returns."""
    db = SessionLocal()
    agent = make_agent(db, name="eval-agent-unwaited")
    dataset = EvalDataset(workspace_id=DEFAULT_WORKSPACE_ID, name="unwaited",
                          items=[{"prompt": "2+2?"}])
    db.add(dataset)
    db.commit()
    env, _calls = stub_environment(monkeypatch)

    res = client.post("/api/eval/runs", json={
        "agent_id": agent.id, "dataset_id": dataset.id, "evaluators": ["Builtin.Helpfulness"]})
    assert res.status_code == 201, res.text
    db.close()
    assert [run_id for _queue, run_id in evaluation_job_watch.runs] == [res.json()["id"]]

    # the hub submits the job from its queue thread, now or in a moment: settle waits for both
    assert evaluation_job_watch.settle() == []

    (job,) = env.submitted
    assert env.executor.wait(job.job_id, timeout_s=0)
    assert env.executor.done(None, job.job_id) is not None
    assert client.get(f"/api/eval/runs/{res.json()['id']}").json()["status"] == "completed"


def test_the_scripted_judge_never_answers_what_its_schema_refuses():
    """The stub environment's judge is told ``score: "Very helpful"`` — a builtin judge's
    label. Asked for a custom judge's NUMBER it must not answer that: strands asks again
    for an output the schema refuses, and a stand-in that repeats itself is asked until the
    library's recursion limit ends the job, over a thousand judge calls later."""
    judge = FakeJudge(overrides={"score": "Very helpful", "reasoning": "clear"})
    custom = {"name": "EvaluationOutput", "inputSchema": {"json": {
        "type": "object", "properties": {
            "score": {"type": "number"}, "test_pass": {"type": "boolean"},
            "reason": {"type": ["string", "null"]}}}}}
    builtin = {"name": "HelpfulnessRating", "inputSchema": {"json": {
        "type": "object", "properties": {
            "score": {"enum": ["Not helpful", "Very helpful"]},
            "reasoning": {"type": "string"}}}}}

    answer = judge.answer_for(custom)
    assert isinstance(answer["score"], float) and answer["test_pass"] is True

    assert judge.answer_for(builtin) == {"score": "Very helpful", "reasoning": "clear"}
