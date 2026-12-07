"""One action per canary, decided on the canary as it is.

A route that reads ``running_action``, runs its gates and only then writes the claim —
without comparing — answers two requests inside that window 202 and gives both a thread:
an ``advance`` that lands on a rollback writes the split back to RUNNING at the next
weights (nearly every new session on the rejected candidate for the
whole restore build), and a ``complete`` beside a ``rollback`` leaves a ledger that names
one version next to a runtime serving the other.

The first test sends the requests together, on real threads through the real route. The
second lands a whole action between a request's authorisation and its claim — the other way
a gate can judge a canary that is no longer there.
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

import app.optimization.canary_service as canary_svc
from app.models.ledger import Agent
from app.optimization import routing
from app.optimization.models import RuntimeCanary
from app.system_agents import service as system_agents
from tests.optimization.test_canary_rollback_routing import (
    STABLE,
    TREATMENT_WINS,
    _DataPlane,
    _load,
    _mint,
    _served_by,
    invoke_service,
)
from tests.optimization.test_canary_routing import _agent, _canary

ROUNDS = 6
TOGETHER = 8


def _action(app, canary_id: str, body: dict) -> tuple[int, str | None]:
    res = TestClient(app).post(f"/api/runtime-canaries/{canary_id}/action", json=body)
    return res.status_code, res.json().get("code")


@pytest.mark.parametrize("ramp_stage, actions", [
    (1, ("rollback", "advance")),    # 50/50, somebody still advancing
    (2, ("rollback", "complete")),   # 1/99: one promotes while the other rejects
])
def test_of_the_requests_that_arrive_together_one_gets_the_canary(
        client, monkeypatch, ramp_stage, actions):
    monkeypatch.setattr(canary_svc, "control_client", MagicMock)
    started: list = []
    monkeypatch.setattr(canary_svc, "_spawn", started.append)  # accepted, and still running

    for _ in range(ROUNDS):
        row = _canary(_agent(), ramp_stage=ramp_stage, verdict=TREATMENT_WINS)
        started.clear()
        gate = threading.Barrier(TOGETHER)

        def send(name: str, canary_id: str = row.id, gate: threading.Barrier = gate):
            gate.wait(timeout=30)
            return _action(client.app, canary_id, {"action": name})

        with ThreadPoolExecutor(TOGETHER) as pool:
            answers = list(pool.map(send, actions * (TOGETHER // len(actions))))

        accepted = [a for a in answers if a[0] == 202]
        assert len(accepted) == 1, answers
        assert sorted(a for a in answers if a[0] != 202) == (
            [(409, "canary.action_in_flight")] * (TOGETHER - 1)), answers
        assert len(started) == 1
        assert _load(RuntimeCanary, row.id).running_action in actions


def test_an_action_is_judged_on_the_canary_it_claimed(client, monkeypatch):
    """A rollback begins, stops the split and fails — all of it after an ``advance`` request
    read the canary and before that request has the claim. The advance is judged on the
    canary it claimed (a rollback began: only the rollback is accepted), not on the one it
    read first; judged on that one it would move the split to 1/99 and back to RUNNING."""
    plane = _DataPlane()
    monkeypatch.setattr(invoke_service, "data_client", lambda _ws=None: plane)
    monkeypatch.setattr(canary_svc, "control_client", MagicMock)
    monkeypatch.setattr(canary_svc, "_spawn", lambda target: target())  # actions run inline
    monkeypatch.setattr(canary_svc.canary_infra, "mint_candidate_version",
                        _mint(fail=RuntimeError("no version")))
    agent_id = _agent()
    row = _canary(agent_id, ramp_stage=1, verdict=TREATMENT_WINS)
    authorise = system_agents.assert_not_system_agent
    landed: list[str] = []

    def a_rollback_lands_meanwhile(*args, **kwargs):
        if not landed:
            landed.append("rollback")
            assert _action(client.app, row.id, {"action": "rollback"})[0] == 202
        return authorise(*args, **kwargs)

    monkeypatch.setattr(system_agents, "assert_not_system_agent", a_rollback_lands_meanwhile)
    res = client.post(f"/api/runtime-canaries/{row.id}/action", json={"action": "advance"})

    assert landed == ["rollback"]
    assert (res.status_code, res.json().get("code")) == (409, "canary.stage_not_ready"), res.text
    assert "retry the rollback" in res.json()["message"]
    stored = _load(RuntimeCanary, row.id)
    assert stored.artifacts["abtest"]["execution_status"] == routing.STOPPED
    assert stored.artifacts["setup"]["ramp_stage"] == 1
    assert stored.running_action is None  # the refused request gave the canary back …
    assert stored.error == "rollback: RuntimeError: no version"  # … as the rollback left it
    served = {_served_by(plane, agent_id, f"new-session-{i:03d}-" + "n" * 24) for i in range(200)}
    assert served == {STABLE}


# ─── the accepted action really runs ─────────────────────────────────────────
EXPECTED = {
    # winner → (canary status, split, ledger version, ledger prompt)
    "rollback": ("rolled_back", routing.STOPPED, "7", "orig"),
    "advance": ("running", routing.RUNNING, "1", "orig"),
    "complete": ("completed", routing.STOPPED, "2", "edited"),
}


@pytest.mark.parametrize("ramp_stage, actions", [
    (1, ("rollback", "advance")),
    (2, ("rollback", "complete")),
    (2, ("rollback",)),
    (2, ("complete",)),
])
def test_the_action_that_wins_runs_alone_and_ends_as_it_would_alone(
        client, monkeypatch, ramp_stage, actions):
    """The first test holds the accepted action as a marker. Here it is a thread inside the
    action's own body, held there while the others are answered: one body is ever entered,
    what the ledger and the route say meanwhile is that action's, and the end state is the
    one the action reaches when nobody else is asking."""
    plane = _DataPlane()
    monkeypatch.setattr(invoke_service, "data_client", lambda _ws=None: plane)
    monkeypatch.setattr(canary_svc, "control_client", MagicMock)
    monkeypatch.setattr(canary_svc.canary_infra, "wait_default_serves", lambda *a, **kw: [])
    monkeypatch.setattr(canary_svc.canary_infra, "mint_candidate_version", _mint("7"))
    threads: list[threading.Thread] = []

    def spawn(target):
        thread = threading.Thread(target=target, daemon=True)
        threads.append(thread)
        thread.start()

    monkeypatch.setattr(canary_svc, "_spawn", spawn)
    entered: list[str] = []
    let_go = threading.Event()
    bodies = {name: getattr(canary_svc, f"act_{name}") for name in ("rollback", "advance",
                                                                    "complete")}

    def held(name: str):
        def body(*args, **kwargs):
            entered.append(name)
            assert let_go.wait(timeout=60)
            return bodies[name](*args, **kwargs)
        return body

    for name in bodies:
        monkeypatch.setattr(canary_svc, f"act_{name}", held(name))

    for _ in range(3):
        agent_id = _agent()
        row = _canary(agent_id, ramp_stage=ramp_stage, verdict=TREATMENT_WINS)
        entered.clear()
        threads.clear()
        let_go.clear()
        gate = threading.Barrier(TOGETHER)

        def send(name: str, canary_id: str = row.id, gate: threading.Barrier = gate):
            gate.wait(timeout=30)
            return _action(client.app, canary_id, {"action": name})

        with ThreadPoolExecutor(TOGETHER) as pool:
            answers = list(pool.map(send, actions * (TOGETHER // len(actions))))
        assert sorted(answers) == [(202, None)] + [(409, "canary.action_in_flight")] * (
            TOGETHER - 1), answers
        tick = threading.Event()
        for _ in range(3000):  # the accepted action's thread reaches its body
            if entered or tick.wait(0.01):
                break
        (winner,) = entered
        # held inside its body: every other action is still refused, nothing is half-written
        assert _action(client.app, row.id, {"action": "rollback"}) == (
            409, "canary.action_in_flight")
        stored = _load(RuntimeCanary, row.id)
        assert (stored.status, stored.running_action) == ("running", winner)
        assert stored.artifacts["abtest"]["execution_status"] == routing.RUNNING

        let_go.set()
        (thread,) = threads
        thread.join(timeout=60)
        assert entered == [winner] and not thread.is_alive()
        stored = _load(RuntimeCanary, row.id)
        agent = _load(Agent, agent_id)
        assert stored.running_action is None and stored.error is None
        assert (stored.status, stored.artifacts["abtest"]["execution_status"], agent.version,
                agent.spec["system_prompt"]) == EXPECTED[winner]
        if winner == "advance":
            assert stored.artifacts["setup"]["ramp_stage"] == ramp_stage + 1
        served = {_served_by(plane, agent_id, f"after-{i:02d}-" + "a" * 30) for i in range(40)}
        assert served <= ({STABLE, "treatabc123"} if winner == "advance" else {None}), served


# ─── the slot does not outlive its action ────────────────────────────────────
def test_an_action_whose_thread_cannot_start_gives_the_canary_back(client, monkeypatch):
    monkeypatch.setattr(canary_svc, "control_client", MagicMock)
    row = _canary(_agent(), ramp_stage=1, verdict=TREATMENT_WINS)

    def no_thread(target):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(canary_svc, "_spawn", no_thread)
    with pytest.raises(RuntimeError, match="can't start new thread"):
        client.post(f"/api/runtime-canaries/{row.id}/action", json={"action": "rollback"})
    assert _load(RuntimeCanary, row.id).running_action is None

    started: list = []
    monkeypatch.setattr(canary_svc, "_spawn", started.append)
    assert _action(client.app, row.id, {"action": "rollback"}) == (202, None)
    assert len(started) == 1


def test_an_action_that_could_not_write_its_release_does_not_keep_the_canary(
        client, monkeypatch):
    """The action ended and every write of its release failed (the ledger was another
    writer's for longer than a write waits). The row still names the action; the thread is
    gone. The next action takes the canary instead of being told to wait for a thread that
    will never finish."""
    plane = _DataPlane()
    monkeypatch.setattr(invoke_service, "data_client", lambda _ws=None: plane)
    monkeypatch.setattr(canary_svc, "control_client", MagicMock)
    monkeypatch.setattr(canary_svc, "_spawn", lambda target: target())
    monkeypatch.setattr(canary_svc, "_sleep", lambda _s: None)
    monkeypatch.setattr(canary_svc.canary_infra, "wait_default_serves", lambda *a, **kw: [])
    monkeypatch.setattr(canary_svc.canary_infra, "mint_candidate_version",
                        _mint(fail=RuntimeError("no version")))
    agent_id = _agent()
    row = _canary(agent_id, ramp_stage=1, verdict=TREATMENT_WINS)
    update = canary_svc._update
    slot = canary_svc._slot
    refused: list = []

    def locked(*args, **kwargs):
        refused.append(kwargs)
        raise RuntimeError("database is locked")

    def no_release(canary_id, **fields):
        return locked(**fields) if "running_action" in fields else update(canary_id, **fields)

    def no_slot_release(canary_id, *, held_by, to):
        return locked(to=to) if to is None else slot(canary_id, held_by=held_by, to=to)

    with monkeypatch.context() as broken:
        broken.setattr(canary_svc, "_update", no_release)
        broken.setattr(canary_svc, "_slot", no_slot_release)
        assert _action(client.app, row.id, {"action": "rollback"}) == (202, None)
    # five tries of the release (§30.11: again after 0.5, 1, 2 and 4 s), then the slot alone
    assert [("running_action" in kwargs, "to" in kwargs) for kwargs in refused] == [
        (True, False)] * 5 + [(False, True)]
    assert _load(RuntimeCanary, row.id).running_action == "rollback"  # and could not

    monkeypatch.setattr(canary_svc.canary_infra, "mint_candidate_version", _mint("7"))
    assert _action(client.app, row.id, {"action": "rollback"}) == (202, None)
    stored = _load(RuntimeCanary, row.id)
    assert (stored.status, stored.running_action, stored.error) == ("rolled_back", None, None)
    assert _load(Agent, agent_id).version == "7"
