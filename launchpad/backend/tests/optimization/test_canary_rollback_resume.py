"""A rollback whose DEFAULT endpoint is not there after one wait.

A rollback publishes a restore version and waits ten minutes for the runtime's DEFAULT
endpoint to be READY on it. A new publish starts DEFAULT's move again, so a retry that
published again could never see the end of a move that takes longer than the wait: the
canary would stay `running` on the stable endpoint, accept nothing but the rollback that
cannot finish, and keep its agent from being re-published or deleted.

A retry waits for the version an earlier attempt published. And a rollback that still
cannot finish has a way out that never takes traffic off the stable endpoint: the agent can
be re-published beside it, and the canary is cleaned up — which is what hands production to
DEFAULT — only once DEFAULT is READY on a version that is not the rejected candidate.
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

import app.optimization.canary_service as canary_svc
import app.routers.agents as agents_router
from app.core.db import SessionLocal
from app.core.errors import AppError
from app.deployer import pipeline
from app.models.ledger import Agent, SpecSnapshot
from app.optimization import routing
from app.optimization.models import RuntimeCanary
from app.services import canary_references
from tests.conftest import settle_deploy_jobs
from tests.optimization.test_canary_rollback_routing import (
    ALL_DEFAULT,
    ALL_STABLE,
    REAL_WAIT_DEFAULT_SERVES,
    RECORDED_DEFAULT,
    STABLE,
    _everyone,
    _load,
    _served_by,
    _sticky_sessions,
    _with_setup_version,
    data,  # noqa: F401 — the fixture
)
from tests.optimization.test_canary_routing import ARN, _agent, _canary

CANDIDATE = "2"


class _Runtime:
    """A runtime whose DEFAULT endpoint arrives on a version ``settles_after`` seconds after
    that version was published — a new publish starts the move again — or never (``None``),
    or fails (``failed``). The clock moves 100 s with every read of it."""

    def __init__(self, monkeypatch, *, settles_after: int | None, failed: bool = False):
        self.settles_after, self.failed = settles_after, failed
        self.default: dict | Exception | None = None  # set: what DEFAULT answers, whatever else
        self.now = 0
        self.published: list[tuple[str, int, str]] = []  # (version, at, system prompt)
        control = MagicMock()
        control.get_agent_runtime_endpoint.side_effect = self.default_endpoint
        control.get_agent_runtime.side_effect = lambda **_: {
            "agentRuntimeVersion": self.newest, "status": "READY"}
        control.list_agent_runtime_endpoints.return_value = {"runtimeEndpoints": []}
        monkeypatch.setattr(canary_svc, "control_client", lambda ws=None: control)
        monkeypatch.setattr(canary_svc.canary_infra, "mint_candidate_version", self.publish)
        monkeypatch.setattr(canary_svc.canary_infra, "wait_default_serves",
                            REAL_WAIT_DEFAULT_SERVES)
        monkeypatch.setattr(canary_svc.canary_infra, "_sleep", lambda _s: None)
        monkeypatch.setattr(canary_svc.canary_infra, "time",
                            SimpleNamespace(monotonic=self.monotonic))

    @property
    def newest(self) -> str:
        return self.published[-1][0] if self.published else CANDIDATE

    def monotonic(self) -> int:
        self.now += 100
        return self.now

    def publish(self, **kw):
        version = str(7 + len(self.published))
        self.published.append((version, self.now, kw["edited_spec"].system_prompt))
        return ("1", version, f"agents/subject/canary/{kw['canary_id']}-restore.zip")

    def default_endpoint(self, **_request) -> dict:
        if isinstance(self.default, Exception):
            raise self.default
        if self.default is not None:
            return {**RECORDED_DEFAULT, **self.default}
        if not self.published:
            return {**RECORDED_DEFAULT, "liveVersion": CANDIDATE}
        version, at, _ = self.published[-1]
        if self.failed:
            return {**RECORDED_DEFAULT, "status": "UPDATE_FAILED", "liveVersion": CANDIDATE,
                    "targetVersion": version, "failureReason": "no capacity"}
        if self.settles_after is not None and self.now - at >= self.settles_after:
            return {**RECORDED_DEFAULT, "liveVersion": version}
        return {**RECORDED_DEFAULT, "status": "UPDATING", "liveVersion": CANDIDATE,
                "targetVersion": version}


def _rollback(canary_id: str) -> RuntimeCanary:
    canary_svc.run_action(canary_id, "rollback",
                          lambda: partial(canary_svc.act_rollback, canary_id))
    return _load(RuntimeCanary, canary_id)


TIMED_OUT = "rollback: TimeoutError: endpoint DEFAULT on subject-abcdefghij is UPDATING "


# ─── a retry waits for what was published ────────────────────────────────────
def test_a_default_that_needs_longer_than_one_wait_is_waited_for_again(data, monkeypatch):  # noqa: F811
    """DEFAULT needs 25 minutes; a wait is 10. The third attempt sees it arrive — on the
    version the first one published."""
    agent_id = _agent()
    row = _canary(agent_id)
    sticky = _sticky_sessions(data, agent_id)
    runtime = _Runtime(monkeypatch, settles_after=1500)

    for attempt in (1, 2):
        stored = _rollback(row.id)
        assert stored.status == "running" and stored.error.startswith(TIMED_OUT), stored.error
        assert "not READY on version 7" in stored.error
        assert _everyone(data, agent_id, sticky, f"after-attempt-{attempt}") == ALL_STABLE
    stored = _rollback(row.id)

    assert [version for version, _, _ in runtime.published] == ["7"]
    assert stored.error is None and stored.status == "rolled_back"
    assert stored.artifacts["rollback"]["restored_version"] == "7"
    assert stored.artifacts["rollback"]["restored_s3_key"].endswith(f"{row.id}-restore.zip")
    assert stored.artifacts["restore_pending"] is None  # nothing is awaited any more
    assert _load(Agent, agent_id).version == "7"
    assert _everyone(data, agent_id, sticky, "after-the-third") == ALL_DEFAULT


def test_a_retry_builds_again_when_the_ledger_spec_is_no_longer_the_one_published(
        data, monkeypatch):  # noqa: F811
    agent_id = _agent()
    row = _canary(agent_id)
    runtime = _Runtime(monkeypatch, settles_after=1500)
    assert _rollback(row.id).status == "running"

    db = SessionLocal()
    try:
        agent = db.get(Agent, agent_id)
        agent.spec = {**agent.spec, "system_prompt": "changed since"}
        db.commit()
    finally:
        db.close()
    runtime.settles_after = 0
    stored = _rollback(row.id)

    assert [(version, prompt) for version, _, prompt in runtime.published] == [
        ("7", "orig"), ("8", "changed since")]
    assert stored.status == "rolled_back" and _load(Agent, agent_id).version == "8"


def test_a_retry_builds_again_after_a_default_that_failed(data, monkeypatch):  # noqa: F811
    """`UPDATE_FAILED` does not become READY by being waited for."""
    agent_id = _agent()
    row = _canary(agent_id)
    runtime = _Runtime(monkeypatch, settles_after=0, failed=True)
    stored = _rollback(row.id)
    assert stored.status == "running"
    assert stored.error == ("rollback: RuntimeError: endpoint DEFAULT on subject-abcdefghij "
                            "entered UPDATE_FAILED: no capacity")

    runtime.failed = False
    stored = _rollback(row.id)
    assert [version for version, _, _ in runtime.published] == ["7", "8"]
    assert stored.status == "rolled_back" and _load(Agent, agent_id).version == "8"


# ─── the way out: traffic stays on the stable endpoint ───────────────────────
EDITED = {"name": "subject", "method": "zip_runtime", "system_prompt": "orig, re-published"}


def _deploy(client, monkeypatch, name: str = "subject") -> str:
    """An agent the console deployed (so it can be re-published through the route), with the
    runtime the canary helpers name. No deploy job runs: a job stays `queued` until a test
    settles it."""
    monkeypatch.setattr(agents_router, "start_deploy_async", lambda job_id: None)
    agent_id = client.post("/api/agents", json={
        **EDITED, "name": name, "system_prompt": "orig"}).json()["agent"]["id"]
    settle_deploy_jobs(agent_id, status="succeeded")
    db = SessionLocal()
    try:
        agent = db.get(Agent, agent_id)
        agent.status, agent.version = "active", "1"
        agent.arn, agent.resource_id = ARN, "subject-abcdefghij"
        db.commit()
    finally:
        db.close()
    return agent_id


@pytest.fixture
def deployed(client, monkeypatch) -> str:
    return _deploy(client, monkeypatch)


def _republished(agent_id: str, version: str) -> None:
    """The re-publish's deploy job finished: the ledger names the version it published."""
    settle_deploy_jobs(agent_id, status="succeeded")
    db = SessionLocal()
    try:
        agent = db.get(Agent, agent_id)
        agent.status, agent.version = "active", version
        db.commit()
    finally:
        db.close()


def _action(client, canary_id: str, action: str):
    res = client.post(f"/api/runtime-canaries/{canary_id}/action", json={"action": action})
    return res.status_code, res.json().get("code"), res.json().get("detail") or {}


def test_a_rollback_that_cannot_finish_ends_by_a_republish_and_never_leaves_the_stable_endpoint(
        client, data, deployed, monkeypatch):  # noqa: F811
    """DEFAULT never arrives on the restore version. The agent is re-published beside the
    canary, the canary keeps every session on the stable endpoint through all of it, and
    cleaning it up is accepted — and releases production to DEFAULT — only once DEFAULT is
    READY on the version the re-publish made."""
    row = _canary(deployed)
    _with_setup_version(row.id, "1")
    sticky = _sticky_sessions(data, deployed)
    runtime = _Runtime(monkeypatch, settles_after=None)
    assert _rollback(row.id).status == "running"
    moving = {"status": "UPDATING", "live_version": CANDIDATE, "target_version": "7"}

    # DEFAULT is on the candidate: the canary is not cleaned up
    status, code, detail = _action(client, row.id, "cleanup")
    assert (status, code) == (409, "canary.cleanup_requires_decision")
    assert (detail["state"], detail["default_endpoint"]) == ("rollback_began", moving)

    # the agent is re-published beside the rollback that began …
    res = client.post(f"/api/agents/{deployed}/redeploy", json=EDITED)
    assert res.status_code == 202, res.text
    # as during any re-publish, the agent takes no turn while its deploy job runs
    with pytest.raises(AppError) as busy:
        _served_by(data, deployed, sticky["T1"])
    assert busy.value.code == "agent.not_active"
    # … and while that job is live the canary publishes nothing itself
    assert _action(client, row.id, "rollback")[:2] == (409, "agent.deploy_in_progress")
    # … nor is production handed to a DEFAULT that job is about to move
    assert _action(client, row.id, "cleanup")[:2] == (409, "agent.deploy_in_progress")

    # the job finished (version 9), DEFAULT has not arrived on it yet: still pinned
    _republished(deployed, "9")
    runtime.default = {"status": "UPDATING", "liveVersion": CANDIDATE, "targetVersion": "9"}
    assert _action(client, row.id, "cleanup")[:2] == (409, "canary.cleanup_requires_decision")
    assert _everyone(data, deployed, sticky, "republished") == ALL_STABLE
    assert _load(RuntimeCanary, row.id).status == "running"

    # DEFAULT is READY on 9. The canary's base moved, so it cannot roll back any more; it is
    # cleaned up, and that is what releases production
    runtime.default = {"liveVersion": "9"}
    assert _action(client, row.id, "rollback")[:2] == (409, "canary.stale_base")
    assert _everyone(data, deployed, sticky, "default-ready") == ALL_STABLE
    assert _action(client, row.id, "cleanup")[0] == 202

    stored = _load(RuntimeCanary, row.id)
    assert stored.status == "cleaned" and "rollback" not in stored.artifacts
    assert stored.artifacts["rollback_abandoned"]["restore_version"] == "7"
    assert stored.artifacts["rollback_abandoned"]["default_endpoint"] == {
        "status": "READY", "live_version": "9", "target_version": None}
    assert _load(Agent, deployed).version == "9"
    assert _everyone(data, deployed, sticky, "cleaned") == ALL_DEFAULT


THROTTLED = ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow down"}},
                        "GetAgentRuntimeEndpoint")


@pytest.mark.parametrize("default, said", [
    ({"liveVersion": CANDIDATE}, {"status": "READY", "live_version": CANDIDATE}),
    ({"status": "UPDATING", "liveVersion": CANDIDATE, "targetVersion": "7"},
     {"status": "UPDATING", "live_version": CANDIDATE}),
    ({"status": "UPDATE_FAILED", "liveVersion": CANDIDATE, "targetVersion": "7"},
     {"status": "UPDATE_FAILED", "live_version": CANDIDATE}),
    # READY on a version neither this rollback nor the ledger knows: not taken for safe
    ({"liveVersion": "5"}, {"status": "READY", "live_version": "5"}),
    # on the restore version, but an update is under way: where it ends is not known yet
    ({"status": "UPDATING", "liveVersion": "7", "targetVersion": "8"},
     {"status": "UPDATING", "live_version": "7"}),
    (THROTTLED, {"error": "ThrottlingException"}),
])
def test_cleanup_does_not_release_a_begun_rollback_to_a_default_that_may_be_the_candidate(
        client, data, monkeypatch, default, said):  # noqa: F811
    agent_id = _agent()
    row = _canary(agent_id)
    runtime = _Runtime(monkeypatch, settles_after=None)
    assert _rollback(row.id).status == "running"

    runtime.default = default
    status, code, detail = _action(client, row.id, "cleanup")

    assert (status, code) == (409, "canary.cleanup_requires_decision")
    assert said.items() <= detail["default_endpoint"].items()
    assert detail["released_on"] == ["1"] and detail["restore_version"] == "7"
    stored = _load(RuntimeCanary, row.id)
    assert stored.status == "running" and "cleanup" not in stored.artifacts
    assert _served_by(data, agent_id, "s" * 40) == STABLE


def test_the_candidate_is_never_a_version_cleanup_releases_on(client, data, monkeypatch):  # noqa: F811
    """A ledger that names the candidate (a half-recorded promotion) does
    not make the candidate a version production may be handed to."""
    agent_id = _agent()
    row = _canary(agent_id)
    runtime = _Runtime(monkeypatch, settles_after=None)
    assert _rollback(row.id).status == "running"
    db = SessionLocal()
    try:
        db.get(Agent, agent_id).version = CANDIDATE
        db.commit()
    finally:
        db.close()

    runtime.default = {"liveVersion": CANDIDATE}
    status, code, detail = _action(client, row.id, "cleanup")
    assert (status, code) == (409, "canary.cleanup_requires_decision")
    assert detail["released_on"] == [] and detail["v_candidate"] == CANDIDATE
    assert _served_by(data, agent_id, "s" * 40) == STABLE


def test_default_on_the_restore_version_is_ended_by_the_rollback_not_by_a_cleanup(
        client, data, monkeypatch):  # noqa: F811
    """DEFAULT did arrive, after the wait had given up. A cleanup then would leave the
    ledger naming the version from before the canary beside a runtime on the restore
    version. It is refused and says what to do: the retry finishes at once and records it."""
    agent_id = _agent()
    row = _canary(agent_id)
    runtime = _Runtime(monkeypatch, settles_after=None)
    assert _rollback(row.id).status == "running"

    runtime.default = {"liveVersion": "7"}
    status, code, detail = _action(client, row.id, "cleanup")
    assert (status, code) == (409, "canary.cleanup_requires_decision")
    assert (detail["state"], detail["restore_version"]) == ("rollback_began", "7")
    assert detail["retry"] == "rollback"
    assert _served_by(data, agent_id, "s" * 40) == STABLE

    stored = _rollback(row.id)
    assert stored.status == "rolled_back" and stored.error is None
    assert [version for version, _, _ in runtime.published] == ["7"]
    assert _load(Agent, agent_id).version == "7"
    assert _served_by(data, agent_id, "t" * 40) is None  # DEFAULT


def test_a_default_that_settled_on_another_version_is_not_waited_for_again(
        data, monkeypatch):  # noqa: F811
    """DEFAULT reads READY on the candidate and names no version it is moving to: it is not
    on its way anywhere, and waiting ten more minutes for the same restore version would end
    the same way every time. The next attempt publishes again."""
    agent_id = _agent()
    row = _canary(agent_id)
    runtime = _Runtime(monkeypatch, settles_after=None)
    runtime.default = {"liveVersion": CANDIDATE}

    for _ in (1, 2):
        stored = _rollback(row.id)
        assert stored.status == "running"
        assert "is READY (version 2), not READY on version" in stored.error
    assert [version for version, _, _ in runtime.published] == ["7", "8"]
    assert _served_by(data, agent_id, "s" * 40) == STABLE


def test_a_retry_builds_again_when_the_runtime_moved_past_the_version_it_published(
        data, monkeypatch):  # noqa: F811
    """A re-publish beside the rollback failed after it had published: the runtime's newest
    version is no longer the restore version, and DEFAULT will not arrive on that one."""
    agent_id = _agent()
    row = _canary(agent_id)
    runtime = _Runtime(monkeypatch, settles_after=1500)
    assert _rollback(row.id).status == "running"
    runtime.published.append(("8", runtime.now, "a deploy that failed afterwards"))

    runtime.settles_after = 0
    stored = _rollback(row.id)

    assert [version for version, _, _ in runtime.published] == ["7", "8", "9"]
    assert stored.status == "rolled_back" and _load(Agent, agent_id).version == "9"


# ─── a re-publish and the canary's own publishes exclude each other ──────────
def _began(agent_id: str) -> RuntimeCanary:
    """A canary whose rollback began and failed (nothing of it is running)."""
    row = _canary(agent_id)
    db = SessionLocal()
    try:
        stored = db.get(RuntimeCanary, row.id)
        stored.artifacts = {**stored.artifacts, "abtest": {
            **stored.artifacts["abtest"], "execution_status": routing.STOPPED}}
        stored.error = "rollback: TimeoutError: DEFAULT is UPDATING"
        db.commit()
    finally:
        db.close()
    return row


def test_a_rollback_sent_while_a_republish_creates_its_job_is_refused(
        client, deployed, monkeypatch):
    """The re-publish has passed the canary and has no deploy job yet: a rollback that
    arrives now would read "no job" and publish beside it. It does not start before the job
    exists, and then the job refuses it."""
    monkeypatch.setattr(canary_svc, "control_client", MagicMock)
    started: list = []
    monkeypatch.setattr(canary_svc, "_spawn", started.append)
    row = _began(deployed)
    create = agents_router.create_deployment  # after the canary guard, before the job row
    arrived: list = []

    with ThreadPoolExecutor(1) as pool:
        def creating(*args, **kwargs):
            rollback = pool.submit(_action, TestClient(client.app), row.id, "rollback")
            arrived.append(rollback)
            # given time to be answered before the job exists; it must not be
            with pytest.raises(TimeoutError):
                rollback.result(timeout=0.5)
            return create(*args, **kwargs)

        monkeypatch.setattr(agents_router, "create_deployment", creating)
        res = client.post(f"/api/agents/{deployed}/redeploy", json=EDITED)
        answered = arrived[0].result(timeout=30)[:2]

    assert res.status_code == 202, res.text
    assert answered == (409, "agent.deploy_in_progress") and started == []
    assert _load(RuntimeCanary, row.id).running_action is None


def test_the_guard_works_in_a_transaction_that_has_already_written(deployed):
    """A recommendation that is accepted with edits pins the agent's version with a write of
    its own and re-publishes in the same transaction: the guard is part of that transaction,
    not a second writer waiting for it."""
    row = _began(deployed)
    db = SessionLocal()
    try:
        agent = db.get(Agent, deployed)
        agent.error = "a write of the caller's own"
        db.flush()
        canary_references.hold_for_republish(db, agent)  # returns; no lock to wait for
        db.rollback()
    finally:
        db.close()
    assert _load(RuntimeCanary, row.id).running_action is None


ROUNDS = 6
ROLLBACKS = 7


def test_of_a_republish_and_the_rollbacks_sent_together_one_starts(client, monkeypatch):
    """The same harness as the action claim's: real threads through the real routes, the
    accepted action held as still running. A re-publish that is accepted has its deploy job
    and no rollback beside it; a rollback that is accepted leaves the agent as it was."""
    monkeypatch.setattr(canary_svc, "control_client", MagicMock)
    started: list = []
    monkeypatch.setattr(canary_svc, "_spawn", started.append)

    for n in range(ROUNDS):
        agent_id = _deploy(client, monkeypatch, name=f"subject-{n}")
        row = _began(agent_id)
        started.clear()
        gate = threading.Barrier(ROLLBACKS + 1)

        def rollback(_n: int, canary_id: str = row.id, gate: threading.Barrier = gate):
            gate.wait(timeout=30)
            return _action(TestClient(client.app), canary_id, "rollback")[:2]

        def republish(agent_id: str = agent_id, name: str = f"subject-{n}",
                      gate: threading.Barrier = gate):
            gate.wait(timeout=30)
            res = TestClient(client.app).post(f"/api/agents/{agent_id}/redeploy",
                                              json={**EDITED, "name": name})
            return res.status_code, res.json().get("code")

        with ThreadPoolExecutor(ROLLBACKS + 1) as pool:
            republished = pool.submit(republish)
            rollbacks = list(pool.map(rollback, range(ROLLBACKS)))
            republished = republished.result()

        answers = [republished, *rollbacks]
        assert [a for a in answers if a[0] == 202] in ([republished], [(202, None)]), answers
        if republished[0] == 202:
            assert started == [] and _load(Agent, agent_id).status == "deploying"
            assert set(rollbacks) <= {(409, "canary.action_in_flight"),
                                      (409, "agent.deploy_in_progress")}, answers
        else:
            assert republished == (409, "agent.in_use"), answers
            assert len(started) == 1 and _load(Agent, agent_id).status == "active"
            assert _load(RuntimeCanary, row.id).running_action == "rollback"


def test_a_republish_that_fails_gives_the_canary_back(client, deployed, monkeypatch):
    """The re-publish staged its writes and then failed. What it staged goes, the canary is
    free for its rollback again, and the caller reads the failure itself."""
    monkeypatch.setattr(canary_svc, "control_client", MagicMock)
    row = _began(deployed)

    def no_job(*args, **kwargs):
        raise RuntimeError("the deploy job could not be created")

    monkeypatch.setattr(agents_router, "create_deployment", no_job)
    with pytest.raises(RuntimeError, match="the deploy job could not be created"):
        client.post(f"/api/agents/{deployed}/redeploy", json=EDITED)

    assert _load(RuntimeCanary, row.id).running_action is None
    assert _load(Agent, deployed).status == "active"
    started: list = []
    monkeypatch.setattr(canary_svc, "_spawn", started.append)
    assert _action(client, row.id, "rollback")[0] == 202 and len(started) == 1


def test_a_republish_is_refused_while_an_action_has_the_canary(client, deployed, monkeypatch):
    monkeypatch.setattr(canary_svc, "control_client", MagicMock)
    monkeypatch.setattr(canary_svc, "_spawn", lambda target: None)  # the rollback is running
    row = _began(deployed)
    assert _action(client, row.id, "rollback")[0] == 202

    res = client.post(f"/api/agents/{deployed}/redeploy", json=EDITED)

    assert (res.status_code, res.json()["code"]) == (409, "agent.in_use"), res.text
    assert _load(Agent, deployed).status == "active"
    assert _load(RuntimeCanary, row.id).running_action == "rollback"


def test_a_canary_nobody_rolled_back_still_keeps_its_agent(client, deployed, monkeypatch):
    """The split is running: a re-publish under it would let a later `complete` put a
    candidate built on the old spec into production. Still refused."""
    row = _canary(deployed)
    res = client.post(f"/api/agents/{deployed}/redeploy", json=EDITED)
    assert (res.status_code, res.json()["code"]) == (409, "agent.in_use"), res.text
    assert _load(RuntimeCanary, row.id).running_action is None
    assert _load(Agent, deployed).status == "active"


def test_a_republish_checks_its_spec_before_it_becomes_the_ledgers_one_writer(
        client, deployed, monkeypatch):
    """One of the checks of a re-publish asks AWS (the tool credentials). While it runs the
    ledger is everybody's to write: another canary's action must not wait for it."""
    monkeypatch.setattr(canary_svc, "control_client", MagicMock)
    _began(deployed)
    other = _canary(_agent())
    validate = agents_router._validate_tool_auth
    wrote: list[str] = []

    def validating(*args, **kwargs):
        canary_svc._update(other.id, progress="another canary's action reports progress")
        wrote.append(_load(RuntimeCanary, other.id).progress)
        return validate(*args, **kwargs)

    monkeypatch.setattr(agents_router, "_validate_tool_auth", validating)
    res = client.post(f"/api/agents/{deployed}/redeploy", json=EDITED)

    assert res.status_code == 202, res.text
    assert wrote == ["another canary's action reports progress"]


# ─── cleanup hands production over before it takes the endpoints away ────────
def test_cleaning_up_a_begun_rollback_releases_production_before_it_deletes_an_endpoint(
        client, data, monkeypatch):  # noqa: F811
    """The stable endpoint is where every session goes until the canary lets go. Deleting it
    first — and waiting up to three minutes for it to disappear — would send every turn of
    that time to an endpoint that is going away. The release is committed first."""
    agent_id = _agent()
    row = _canary(agent_id)
    runtime = _Runtime(monkeypatch, settles_after=None)
    assert _rollback(row.id).status == "running"
    _republished(agent_id, "9")
    runtime.published.append(("9", runtime.now, "the re-publish"))
    runtime.default = {"liveVersion": "9"}
    control = canary_svc.control_client()
    seen: list[tuple] = []

    def a_turn_now(what: str):
        def call(**kwargs):
            stored = _load(RuntimeCanary, row.id)
            seen.append((what, kwargs.get("endpointName"), stored.status,
                         _served_by(data, agent_id, f"during-{len(seen):02d}-" + "d" * 30)))
            return {"runtimeEndpoints": []}
        return call

    control.delete_agent_runtime_endpoint.side_effect = a_turn_now("delete")
    control.list_agent_runtime_endpoints.side_effect = a_turn_now("list")
    deleted: list[str] = []
    monkeypatch.setattr(canary_svc.canary_infra, "delete_object_quiet",
                        lambda key, workspace, **kw: deleted.append(key))

    assert _action(client, row.id, "cleanup")[0] == 202

    assert [(what, name) for what, name, _, _ in seen][:2] == [
        ("delete", STABLE), ("delete", "treatabc123")]
    # still `running` while its resources go — and no turn is sent to them any more
    assert {(status, served) for _, _, status, served in seen} == {("running", None)}
    stored = _load(RuntimeCanary, row.id)
    assert stored.status == "cleaned"
    assert stored.artifacts["rollback_abandoned"]["default_endpoint"] == {
        "status": "READY", "live_version": "9", "target_version": None}
    # the restore version this rollback published serves nobody: its zip goes with the canary
    assert deleted == [f"agents/subject/canary/{row.id}-restore.zip"]


def test_a_cleanup_that_stops_after_the_release_is_finished_by_a_cleanup(
        client, data, monkeypatch):  # noqa: F811
    """Production was handed to DEFAULT and the teardown then failed. The canary no longer
    routes anything; it accepts the cleanup again — whatever DEFAULT does by then — and
    nothing else."""
    agent_id = _agent()
    row = _canary(agent_id)
    runtime = _Runtime(monkeypatch, settles_after=None)
    assert _rollback(row.id).status == "running"
    _republished(agent_id, "9")
    runtime.default = {"liveVersion": "9"}
    monkeypatch.setattr(canary_svc.canary_infra, "delete_object_quiet", lambda *a, **kw: None)
    drop = routing.delete_assignments

    def cannot(canary_id):
        raise RuntimeError("the assignments could not be deleted")

    monkeypatch.setattr(routing, "delete_assignments", cannot)
    assert _action(client, row.id, "cleanup")[0] == 202
    stored = _load(RuntimeCanary, row.id)
    assert stored.status == "running"
    assert stored.error == "cleanup: RuntimeError: the assignments could not be deleted"
    assert _served_by(data, agent_id, "s" * 40) is None  # DEFAULT: the release stands

    runtime.default = {"status": "UPDATING", "liveVersion": "9", "targetVersion": "10"}
    assert _action(client, row.id, "rollback")[:2] == (409, "canary.stage_not_ready")
    monkeypatch.setattr(routing, "delete_assignments", drop)
    assert _action(client, row.id, "cleanup")[0] == 202
    stored = _load(RuntimeCanary, row.id)
    assert stored.status == "cleaned" and stored.error is None
    assert stored.artifacts["rollback_abandoned"]["default_endpoint"]["live_version"] == "9"


def test_cleanup_keeps_the_zip_of_the_version_default_still_serves(data, monkeypatch):  # noqa: F811
    """A later re-publish made a newer version the runtime's newest while DEFAULT is still
    on the restore version: that version's zip is the one production runs from."""
    agent_id = _agent()
    row = _canary(agent_id)
    runtime = _Runtime(monkeypatch, settles_after=0)
    assert _rollback(row.id).status == "rolled_back"
    runtime.published.append(("10", runtime.now, "a later re-publish"))
    runtime.default = {"status": "UPDATING", "liveVersion": "7", "targetVersion": "10"}
    deleted: list[str] = []
    monkeypatch.setattr(canary_svc.canary_infra, "delete_object_quiet",
                        lambda key, workspace, **kw: deleted.append(key))

    results = canary_svc.act_cleanup(row.id, lambda _m: None)

    kept = [r for r in results if r["category"].endswith("-restore.zip")]
    assert deleted == [] and [r["status"] for r in kept] == ["skipped"]
    assert _load(RuntimeCanary, row.id).status == "cleaned"


# ─── a re-publish beside the rollback that fails ─────────────────────────────
def _fail_the_republish(agent_id: str, stage: str, *, accepted_as: str | None = None) -> None:
    """Run the re-publish's queued deploy job; it fails in ``stage``. With ``accepted_as``
    the deploy stage fails after `UpdateAgentRuntime` was accepted: the ledger already
    names that version, as the zip method writes it before the runtime is READY."""
    method = f"fails-in-{stage}-{agent_id[:6]}"

    def fails(ctx, agent):
        if accepted_as is not None:
            db = ctx.session()
            try:
                db.get(Agent, agent.id).version = accepted_as
                db.commit()
            finally:
                db.close()
        raise RuntimeError(f"the {stage} stage failed")

    pipeline.register_method(method, {
        "generate": lambda ctx, agent: pipeline.StageResult(detail="ok"), stage: fails})
    db = SessionLocal()
    try:
        job, _deployment, _stage = pipeline.in_flight_deploy_job(db, agent_id)
        db.get(Agent, agent_id).method = method
        db.commit()
        job_id = job.id
    finally:
        db.close()
    pipeline.execute_deploy_job(job_id)
    db = SessionLocal()
    try:
        db.get(Agent, agent_id).method = "zip_runtime"
        db.commit()
    finally:
        db.close()


def _ledger(agent_id: str) -> tuple:
    agent = _load(Agent, agent_id)
    return agent.status, agent.version, agent.spec["system_prompt"]


def test_a_republish_that_fails_before_it_deploys_leaves_the_ledger_as_the_rollback_found_it(
        client, data, deployed, monkeypatch):  # noqa: F811
    """The re-publish wrote its spec onto the agent and then failed while packaging. A
    rollback publishes the agent's ledger spec: retried now, it must not publish the spec
    that never deployed and record the canary as rolled back."""
    row = _canary(deployed)
    _with_setup_version(row.id, "1")
    runtime = _Runtime(monkeypatch, settles_after=None)
    assert _rollback(row.id).status == "running"
    assert client.post(f"/api/agents/{deployed}/redeploy", json=EDITED).status_code == 202

    _fail_the_republish(deployed, "package")

    assert _ledger(deployed) == ("active", "1", "orig")
    runtime.settles_after = 0
    stored = _rollback(row.id)
    assert [(version, prompt) for version, _, prompt in runtime.published] == [("7", "orig")]
    assert stored.status == "rolled_back" and _ledger(deployed) == ("active", "7", "orig")
    assert _served_by(data, deployed, "s" * 40) is None  # DEFAULT, on the restored spec


def test_a_rollback_does_not_publish_a_spec_that_never_deployed(
        client, data, deployed, monkeypatch):  # noqa: F811
    """The same, where nothing put the ledger back (the job was cut, not finished): the
    newest publish of the agent holds the ledger's spec and never deployed. The rollback is
    refused instead of publishing it."""
    row = _canary(deployed)
    _with_setup_version(row.id, "1")
    db = SessionLocal()
    try:  # what setup records beside the version: the ledger spec it was set up on
        stored = db.get(RuntimeCanary, row.id)
        stored.artifacts = {**stored.artifacts, "setup": {
            **stored.artifacts["setup"],
            "agent_spec_sha256": canary_svc._spec_digest(db.get(Agent, deployed).spec)}}
        db.commit()
    finally:
        db.close()
    runtime = _Runtime(monkeypatch, settles_after=None)
    assert _rollback(row.id).status == "running"
    assert client.post(f"/api/agents/{deployed}/redeploy", json=EDITED).status_code == 202
    settle_deploy_jobs(deployed, status="failed")
    db = SessionLocal()
    try:
        db.get(Agent, deployed).status = "active"
        db.commit()
        newest = db.query(SpecSnapshot).filter_by(agent_id=deployed).order_by(
            SpecSnapshot.seq.desc()).first()
        assert newest.aws_version is None and newest.spec["system_prompt"] == EDITED[
            "system_prompt"]
    finally:
        db.close()

    runtime.settles_after = 0
    status, code, detail = _action(client, row.id, "rollback")

    assert (status, code) == (409, "canary.stale_base")
    assert detail["reason"] == "undeployed_spec" and detail["action"] == "rollback"
    assert [version for version, _, _ in runtime.published] == ["7"]
    assert _load(RuntimeCanary, row.id).status == "running"
    assert _served_by(data, deployed, "s" * 40) == STABLE


def test_a_republish_that_fails_while_it_deploys_does_not_take_the_rollback_away(
        client, data, deployed, monkeypatch):  # noqa: F811
    """`UpdateAgentRuntime` was accepted (the ledger named version 8) and the runtime never
    became READY. The agent is `failed` and takes no turn, as after any such failure — but
    the canary's base did not move to a version that never served, so the rollback is still
    there, and it brings the agent back."""
    row = _canary(deployed)
    _with_setup_version(row.id, "1")
    runtime = _Runtime(monkeypatch, settles_after=None)
    assert _rollback(row.id).status == "running"
    assert client.post(f"/api/agents/{deployed}/redeploy", json=EDITED).status_code == 202

    _fail_the_republish(deployed, "deploy", accepted_as="8")
    runtime.published.append(("8", runtime.now, EDITED["system_prompt"]))

    assert _ledger(deployed) == ("failed", "1", "orig")
    with pytest.raises(AppError) as refused:
        _served_by(data, deployed, "s" * 40)
    assert refused.value.code == "agent.not_active"
    assert _action(client, row.id, "cleanup")[:2] == (409, "canary.cleanup_requires_decision")
    assert _action(client, row.id, "complete")[:2] == (409, "canary.stage_not_ready")

    runtime.settles_after = 0
    assert _action(client, row.id, "rollback")[0] == 202
    stored = _load(RuntimeCanary, row.id)
    assert stored.status == "rolled_back" and stored.error is None
    assert [(version, prompt) for version, _, prompt in runtime.published][-1] == ("9", "orig")
    assert _ledger(deployed) == ("active", "9", "orig")
    assert _served_by(data, deployed, "t" * 40) is None  # DEFAULT


# ─── the second line: an action that got past the claim ──────────────────────
def test_an_advance_does_not_write_the_split_back_over_a_rollback(data, monkeypatch):  # noqa: F811
    """What the claim prevents, with the claim out of the way: a rollback stopped the split
    after the advance read the row. The advance writes what it changes onto the row as it is
    then, or nothing."""
    agent_id = _agent()
    row = _canary(agent_id, ramp_stage=1, verdict={"verdict": "treatment-wins",
                                                   "significant": True})
    reweight = routing.reweight

    def a_rollback_stops_the_split(*args, **kwargs):
        canary_svc.set_ab_execution_status(row.id, routing.STOPPED)
        return reweight(*args, **kwargs)

    monkeypatch.setattr(routing, "reweight", a_rollback_stops_the_split)
    with pytest.raises(AppError) as refused:
        canary_svc.act_advance(row.id, lambda _m: None, allow_non_significant=False)

    assert refused.value.code == "canary.stage_not_ready"
    stored = _load(RuntimeCanary, row.id)
    assert stored.artifacts["abtest"]["execution_status"] == routing.STOPPED
    assert stored.artifacts["setup"]["ramp_stage"] == 1
    assert _served_by(data, agent_id, "s" * 40) == STABLE


def test_a_complete_does_not_promote_over_a_rollback_that_finished(data, monkeypatch):  # noqa: F811
    agent_id = _agent()
    row = _canary(agent_id, ramp_stage=2, verdict={"verdict": "treatment-wins",
                                                   "significant": True})
    _Runtime(monkeypatch, settles_after=0)
    verdict = canary_svc.locked_verdict

    def a_rollback_finishes(read):
        assert _rollback(row.id).status == "rolled_back"
        return verdict(read)

    monkeypatch.setattr(canary_svc, "locked_verdict", a_rollback_finishes)
    with pytest.raises(AppError) as refused:
        canary_svc.act_complete(row.id, lambda _m: None, allow_non_significant=False)

    assert refused.value.code == "canary.stage_not_ready"
    stored = _load(RuntimeCanary, row.id)
    assert stored.status == "rolled_back" and "complete" not in stored.artifacts
    agent = _load(Agent, agent_id)
    assert (agent.version, agent.spec["system_prompt"]) == ("7", "orig")


def test_a_rollback_does_not_record_itself_over_a_promotion(data, monkeypatch):  # noqa: F811
    agent_id = _agent()
    row = _canary(agent_id, ramp_stage=2, verdict={"verdict": "treatment-wins",
                                                   "significant": True})
    runtime = _Runtime(monkeypatch, settles_after=0)
    publish = runtime.publish

    def a_promotion_lands(**kw):
        # the rollback already stopped the split; the promotion is written past every gate
        canary_svc._update(row.id, status="completed", stage="complete")
        return publish(**kw)

    monkeypatch.setattr(canary_svc.canary_infra, "mint_candidate_version", a_promotion_lands)
    with pytest.raises(AppError) as refused:
        canary_svc.act_rollback(row.id, lambda _m: None)

    assert refused.value.code == "canary.stage_not_ready"
    stored = _load(RuntimeCanary, row.id)
    assert stored.status == "completed" and "rollback" not in stored.artifacts
    assert _load(Agent, agent_id).version == "1"
