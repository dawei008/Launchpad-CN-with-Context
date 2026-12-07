# ruff: noqa: F811 — pytest fixtures are imported explicitly
"""A replay the hub cut short says so on the run.

When the person who started an evaluation run is disabled while the run is replaying, the
hub ends the job's credential (``eval_tokens.standing`` on the next poll) and the worker
sends no further scenario. The run's reason is then ``evaluation.replay_initiator_inactive``
itself: ended ``completed`` with ``some_records_errored``, the code would stand only in the
per-scenario detail, on a run that cannot be removed.

Everything here runs for real: the route, the run's watcher, the credential the hub issues
and ends, and the worker (``jobs_batch.run_job``) reading that credential before each turn.
The only stand-in is the agent's answer.
"""

from __future__ import annotations

import time

import pytest

import app.evaluation.service as svc
from app.core.db import SessionLocal
from app.evaluation import run_failure
from app.evaluation.models import EvalDataset
from app.services import eval_tokens
from app.services import users as users_service
from tests.evaluation.replay_as import confirmation
from tests.evaluation.test_runs_flow import wait_terminal
from tests.policy_principal.conftest import signer  # noqa: F401
from tests.policy_principal.test_replay_entrances import admin, app, governed, world  # noqa: F401
from tests.test_visibility import _add

INACTIVE = "evaluation.replay_initiator_inactive"
QUESTIONS = ["what is 6 x 7", "what is 7 x 8", "what is 8 x 9"]


@pytest.fixture
def three_questions(world):
    world.dataset = _add(EvalDataset(name="three questions", kind="legacy",
                                     items=[{"prompt": prompt} for prompt in QUESTIONS]))
    return world


def _start(client, world):
    return client.post("/api/eval/runs", json={
        "agent_id": world.agent, "dataset_id": world.dataset,
        "evaluators": ["Builtin.Helpfulness"], "wait_seconds": 0,
        **confirmation(client, world.agent, dataset_id=world.dataset)})


def _while_the_first_scenario_answers(world, act):
    """``act(job_id)`` runs once, inside the first turn the worker sends."""
    inner = world.env.worker_env.invoke
    acted: list[str] = []

    def invoke(prompt, session_id, session_spec):
        if not acted:
            acted.append(session_id)
            act(world.env.submitted[-1].job_id)
        return inner(prompt, session_id, session_spec)

    world.env.worker_env.invoke = invoke


def _disable(user_id: str) -> None:
    with SessionLocal() as db:
        db.get(users_service.User, user_id).status = users_service.STATUS_DISABLED
        db.commit()


def _until_the_hub_ended_the_credential(job_id: str, timeout: float = 10.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if eval_tokens.ended([job_id]):
            return
        time.sleep(0.02)
    raise AssertionError("the run's watcher did not end the credential of a disabled initiator")


def test_a_run_whose_initiator_was_disabled_half_way_is_failed_and_says_why(
        three_questions, governed):
    world = three_questions

    def disabled_half_way(job_id: str) -> None:
        _disable(world.eva_id)
        _until_the_hub_ended_the_credential(job_id)

    _while_the_first_scenario_answers(world, disabled_half_way)
    res = _start(world.eva, world)
    assert res.status_code == 201, res.text
    # eva cannot read it any more; an administrator does
    run = wait_terminal(world.carol, res.json()["id"])

    assert world.calls["n"] == 1, "a scenario was sent after the initiator had been disabled"
    assert run["status"] == "failed", run
    assert run["error"].startswith(f"{INACTIVE}: the replay stopped before it finished")
    assert "may not act any more" in run["error"] and "start it again" in run["error"]
    # the reason is the code itself, not "some records errored"
    assert run["error_code"] == "app_error"
    assert run["error_params"]["code"] == INACTIVE
    # what was replayed until then is kept, and the detail still names every unsent scenario
    assert [(s["evaluatorId"], s["sessions_n"]) for s in run["scores"]] == [
        ("Builtin.Helpfulness", 1)]
    failures = run["session_failures"]
    assert (failures["kind"], failures["failed"], failures["total"]) == ("not_sent", 2, 3)
    assert all(f" was not sent: {INACTIVE}: " in s["message"] for s in failures["sessions"])
    # nothing of the job's credential is left behind
    assert eval_tokens.ended([world.env.submitted[-1].job_id]) == {}
    assert not any(key.endswith("tokens.json") for key in governed.objects)

    # a run that produced no whole result can be removed (a completed one cannot)
    deleted = world.carol.delete(f"/api/eval/runs/{run['id']}")
    assert deleted.status_code == 200, deleted.text


def test_a_run_whose_initiator_stayed_is_completed_as_before(three_questions, governed):
    world = three_questions
    res = _start(world.eva, world)
    assert res.status_code == 201, res.text
    run = wait_terminal(world.eva, res.json()["id"])
    assert (run["status"], run["error"], run["error_code"]) == ("completed", None, None)
    assert world.calls["n"] == 3
    kept = world.eva.delete(f"/api/eval/runs/{run['id']}")
    assert kept.status_code == 409 and kept.json()["code"] == "run.not_deletable"


def test_an_initiator_disabled_after_the_last_turn_cut_nothing_short(three_questions, governed):
    """The credential ends while the judges are still scoring: every scenario was sent as the
    person who started the run, and the run is what it would have been."""
    world = three_questions
    inner = world.env.worker_env.invoke
    seen: list[str] = []

    def invoke(prompt, session_id, session_spec):
        seen.append(session_id)
        answer = inner(prompt, session_id, session_spec)
        if len(seen) == len(QUESTIONS):  # the last turn has gone out
            _disable(world.eva_id)
            _until_the_hub_ended_the_credential(world.env.submitted[-1].job_id)
        return answer

    world.env.worker_env.invoke = invoke
    res = _start(world.eva, world)
    assert res.status_code == 201, res.text
    run = wait_terminal(world.carol, res.json()["id"])
    assert (run["status"], run["error"]) == ("completed", None), run
    assert world.calls["n"] == 3 and run["session_failures"] is None


# ── the rule itself ───────────────────────────────────────────────────────────


def _failures(*messages: str, kind: str = "not_sent") -> dict:
    return {"total": 4, "failed": len(messages), "kind": kind, "sessions": [
        {"session_id": f"s{i}", "index": i, "kind": kind, "error_type": "x", "message": m}
        for i, m in enumerate(messages, 1)]}


def _not_sent(code: str) -> str:
    return f"scenario q was not sent: {code}: why"


def test_only_a_credential_the_hub_ended_and_a_scenario_not_sent_for_it_make_a_run_cut_short():
    ended = {"job-1": INACTIVE}
    text = svc.replay_cut_short(_failures(_not_sent(INACTIVE)), ended, ["job-1"])
    assert text is not None and len(text) <= 500
    assert run_failure.classify(text) == {
        "code": "app_error", "params": {"code": INACTIVE, "message": text.split(": ", 1)[1]}}
    # the hub ended nothing: a scenario the worker could not send for a reason of its own
    # is one errored scenario of a run that went on (completed with errors)
    assert svc.replay_cut_short(_failures(_not_sent(INACTIVE)), {}, ["job-1"]) is None
    assert svc.replay_cut_short(
        _failures(_not_sent("evaluation.replay_credential_unavailable")), ended,
        ["job-1"]) is None
    # ended, and nothing was refused for it
    assert svc.replay_cut_short(None, ended, ["job-1"]) is None
    assert svc.replay_cut_short(
        _failures("judge failed: was not sent: " + INACTIVE + ": x", kind="evaluator_error"),
        ended, ["job-1"]) is None
    # another job's credential
    assert svc.replay_cut_short(_failures(_not_sent(INACTIVE)), ended, ["job-2"]) is None


def test_any_other_reason_the_hub_ends_a_credential_for_is_named_the_same_way():
    code = eval_tokens.CODE_TARGET_CHANGED
    text = svc.replay_cut_short(_failures(_not_sent(code)), {"job-1": code}, ["job-1"]) or ""
    assert text.startswith(f"{code}: the replay stopped before it finished")
    assert run_failure.payload(text)["error_params"]["code"] == code


# ── a canary's round of traffic: the same rule ────────────────────────────────


def _traffic_round(world, monkeypatch, *, disable: str | None, refused_with: str):
    """One round of three sessions through the real ``act_traffic`` / ``traffic.run`` and the
    real credential; the worker is scripted: it answers the first session and reports the
    other two as not sent (``refused_with``), as ``jobs_batch`` records a turn it refused.
    ``disable``: that account is disabled while the job runs."""
    import app.optimization.canary_service as canary_svc
    from app.optimization import traffic
    from tests.evaluation.fakes import FakeExecutor
    from tests.policy_principal.test_replay_entrances import _canary

    row = _canary(world.agent)
    executor = FakeExecutor()
    recorded: list[dict] = []
    monkeypatch.setattr(canary_svc.eval_executor, "select_executor",
                        lambda settings, *, job_type: executor)
    monkeypatch.setattr(canary_svc.eval_executor, "assert_executor_ready", lambda *a: None)
    monkeypatch.setattr(canary_svc, "ab_metrics", lambda row: ({}, {}))
    monkeypatch.setattr(
        canary_svc, "_record_traffic_attempt",
        lambda canary_id, row, result, *a, **k: recorded.append({**result, **k}) or result)
    polls: list[int] = []

    def sleep(*_a, **_k):
        polls.append(1)
        job = executor.submitted[-1]
        if len(polls) == 1 and disable:
            _disable(disable)  # the next poll asks whether the round may still be sent
            return
        sessions = [s["session_id"] for s in job.spec["sessions"]]
        executor.invocations = lambda ws, job_id: [
            {"session_id": sessions[0], "status": "ok"},
            *[{"session_id": sid, "status": "failed", "code": refused_with,
               "error_kind": "identity"} for sid in sessions[1:]]]
        executor.complete(job.job_id, [])

    monkeypatch.setattr(traffic, "_sleep", sleep)
    return row, recorded, lambda who: canary_svc.act_traffic(
        row.id, list(QUESTIONS), {"dataset_id": "d"}, lambda message: None, initiator=who)


def test_a_round_of_traffic_whose_initiator_was_disabled_half_way_fails_with_the_reason(
        world, governed, monkeypatch):
    from app.optimization import traffic
    from tests.test_conversation_privacy import _person

    dana_id, _dana = _person(app_of(world), "dana", permissions={"agents.deploy": True})
    _row, recorded, send = _traffic_round(world, monkeypatch, disable=dana_id,
                                          refused_with=INACTIVE)
    with pytest.raises(traffic.ReplayJobFailed) as failed:
        send(eval_tokens.Initiator("dana", "member", dana_id))
    assert str(failed.value).startswith(f"{INACTIVE}: the replay stopped before it finished")
    assert run_failure.classify(str(failed.value))["params"]["code"] == INACTIVE
    # what did go out is evidence of the attempt, recorded with the reason
    assert (failed.value.result["sent"], failed.value.result["failed"]) == (1, 2)
    (attempt,) = recorded
    assert attempt["sent"] == 1 and attempt["error"].startswith(f"{INACTIVE}: ")


def test_a_round_of_traffic_nobody_cut_short_is_settled_as_before(world, governed,
                                                                  monkeypatch):
    """Sessions the worker could not send for a reason of its own, the initiator still in
    good standing: the round's result with its counts, no failure raised."""
    _row, recorded, send = _traffic_round(
        world, monkeypatch, disable=None,
        refused_with="evaluation.replay_credential_unavailable")
    result = send(eval_tokens.Initiator("carol", "admin", world.carol_id))
    assert (result["sent"], result["failed"]) == (1, 2)
    assert [attempt.get("error") for attempt in recorded] == [None]


def app_of(world):
    """The application the world's clients talk to (``_person`` signs a new one in)."""
    return world.carol.app


def test_the_console_has_its_own_sentence_for_the_code_in_both_languages():
    import json
    from pathlib import Path

    frontend = Path(__file__).resolve().parents[3] / "frontend" / "src"
    assert f'"{INACTIVE}": "runFailure.app.replay_initiator_inactive"' in (
        frontend / "v2" / "runFailure.ts").read_text()
    for language in ("en", "zh-CN"):
        catalogue = json.loads((frontend / "locales" / language / "common.json").read_text())
        assert catalogue["runFailure"]["app"]["replay_initiator_inactive"]
