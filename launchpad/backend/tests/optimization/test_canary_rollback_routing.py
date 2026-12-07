"""Where live traffic goes while a canary is being decided.

Setup's mint moves the runtime's DEFAULT endpoint to the candidate, so a turn that is sent
without a named endpoint is served by the candidate. A rollback that stopped the split
before the restore version exists would leave nothing naming the stable endpoint: for the
whole build — and for good when the build fails or the backend restarts — every session
would be served by the version that has just been rejected.

These tests read the route while the restore version is being built, after a build that
failed, and after a backend restart in the middle of one. The route is read where it takes
effect — the ``qualifier`` the one invoke chain hands the data plane (no ``qualifier`` =
DEFAULT).
"""

from __future__ import annotations

import json
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import app.optimization.canary_service as canary_svc
from app.core.db import SessionLocal
from app.core.errors import AppError
from app.models.ledger import Agent, SpecSnapshot
from app.optimization import routing
from app.optimization.models import RuntimeCanary
from app.services import invoke as invoke_service
from tests.conftest import ws_ctx
from tests.optimization.test_canary_routing import _agent, _canary

WS = ws_ctx()
STABLE, TREATMENT = "stableabc123", "treatabc123"
DEFAULT = None  # no qualifier: the runtime's DEFAULT endpoint
TREATMENT_WINS = {"verdict": "treatment-wins", "significant": True}


class _Body:
    def read(self) -> bytes:
        return b'{"result": "ok"}'


class _DataPlane:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def invoke_agent_runtime(self, **kwargs):
        self.calls.append(kwargs)
        return {"response": _Body(), "contentType": "application/json"}


@pytest.fixture
def data(monkeypatch) -> _DataPlane:
    plane = _DataPlane()
    monkeypatch.setattr(invoke_service, "data_client", lambda _ws=None: plane)
    monkeypatch.setattr(canary_svc, "control_client", MagicMock)
    monkeypatch.setattr(canary_svc, "_spawn", lambda target: target())  # actions run inline
    # DEFAULT is READY on whatever the build published, unless a test says otherwise
    monkeypatch.setattr(canary_svc.canary_infra, "wait_default_serves", lambda *a, **kw: [])
    return plane


def _load(model, row_id: str):
    db = SessionLocal()
    try:
        return db.get(model, row_id)
    finally:
        db.close()


def _turn(data: _DataPlane, agent_id: str, session_id: str) -> dict:
    """One live turn through the invoke chain; the call the data plane received."""
    invoke_service.invoke_agent_text(_load(Agent, agent_id), "hello", session_id=session_id,
                                     workspace=WS, actor_id="default")
    return data.calls[-1]


def _served_by(data: _DataPlane, agent_id: str, session_id: str) -> str | None:
    return _turn(data, agent_id, session_id).get("qualifier")


def _sticky_sessions(data: _DataPlane, agent_id: str) -> dict[str, str]:
    """One session already talking to each arm before the decision: ``{arm: session id}``."""
    sticky: dict[str, str] = {}
    for i in range(2000):
        sid = f"before-the-decision-{i:05d}" + "x" * 16
        served = _served_by(data, agent_id, sid)
        sticky.setdefault("T1" if served == TREATMENT else "C", sid)
        if len(sticky) == 2:
            return sticky
    raise AssertionError(f"no session on each arm: {sticky}")


def _everyone(data: _DataPlane, agent_id: str, sticky: dict[str, str], tag: str) -> dict:
    """The endpoint serving the session that was on control, the one that was on the
    candidate, and one that starts now."""
    return {
        "was on control": _served_by(data, agent_id, sticky["C"]),
        "was on the candidate": _served_by(data, agent_id, sticky["T1"]),
        "new": _served_by(data, agent_id, f"starts-{tag}-" + "n" * 30),
    }


ALL_STABLE = {"was on control": STABLE, "was on the candidate": STABLE, "new": STABLE}
ALL_DEFAULT = {"was on control": DEFAULT, "was on the candidate": DEFAULT, "new": DEFAULT}


def _mint(restored: str = "7", *, seen: dict | None = None, observe=None, fail=None):
    def mint(**kw):
        if observe is not None:
            seen["during"] = observe()
        if fail is not None:
            raise fail
        return ("1", restored, f"agents/subject/canary/{kw['canary_id']}-restore.zip")
    return mint


def _rollback(canary_id: str) -> None:
    canary_svc.run_action(canary_id, "rollback",
                          lambda: partial(canary_svc.act_rollback, canary_id))


# ─── the three moments ───────────────────────────────────────────────────────
@pytest.mark.parametrize("ramp_stage", [0, 1, 2])  # 90/10, 50/50, 1/99
def test_every_session_is_on_the_stable_endpoint_while_the_restore_version_is_built(
        data, monkeypatch, ramp_stage):
    agent_id = _agent()
    row = _canary(agent_id, ramp_stage=ramp_stage)
    sticky = _sticky_sessions(data, agent_id)
    seen: dict = {}

    def during_the_build() -> dict:
        return {"routes": _everyone(data, agent_id, sticky, "during-the-build"),
                "status": _load(RuntimeCanary, row.id).status,
                "ledger_version": _load(Agent, agent_id).version}

    monkeypatch.setattr(canary_svc.canary_infra, "mint_candidate_version",
                        _mint(seen=seen, observe=during_the_build))
    _rollback(row.id)

    # nobody is served the rejected candidate while its replacement does not exist yet —
    # not the 10 % / 50 % / 99 % that were on it, and not through DEFAULT
    assert seen["during"]["routes"] == ALL_STABLE
    assert seen["during"]["status"] == "running" and seen["during"]["ledger_version"] == "1"
    # the restore version is READY and recorded: DEFAULT serves it, nothing is pinned
    stored = _load(RuntimeCanary, row.id)
    assert stored.error is None and stored.status == "rolled_back"
    assert stored.artifacts["abtest"]["execution_status"] == "STOPPED"
    assert _load(Agent, agent_id).version == "7"
    assert _everyone(data, agent_id, sticky, "after-the-rollback") == ALL_DEFAULT


def test_a_restore_build_that_fails_leaves_every_session_on_the_stable_endpoint(
        data, monkeypatch):
    agent_id = _agent()
    row = _canary(agent_id)
    sticky = _sticky_sessions(data, agent_id)
    monkeypatch.setattr(
        canary_svc.canary_infra, "mint_candidate_version",
        _mint(fail=RuntimeError("pip install failed (no version was published)")))
    _rollback(row.id)

    stored = _load(RuntimeCanary, row.id)
    assert stored.status == "running" and stored.running_action is None
    assert stored.error.startswith("rollback: RuntimeError: pip install failed")
    # the ledger still says v_current — and v_current is what every session gets
    assert _load(Agent, agent_id).version == "1"
    assert _everyone(data, agent_id, sticky, "after-the-failure") == ALL_STABLE

    # the retry finishes it
    monkeypatch.setattr(canary_svc.canary_infra, "mint_candidate_version", _mint("8"))
    _rollback(row.id)
    assert _load(RuntimeCanary, row.id).status == "rolled_back"
    assert _load(Agent, agent_id).version == "8"
    assert _everyone(data, agent_id, sticky, "after-the-retry") == ALL_DEFAULT


class _BackendDied(BaseException):
    """The process ended: no ``except Exception`` of the action thread sees it."""


def test_a_backend_restart_during_the_restore_build_leaves_every_session_on_the_stable_endpoint(
        data, monkeypatch):
    agent_id = _agent()
    row = _canary(agent_id, ramp_stage=1)
    sticky = _sticky_sessions(data, agent_id)
    monkeypatch.setattr(canary_svc.canary_infra, "mint_candidate_version",
                        _mint(fail=_BackendDied()))
    with pytest.raises(_BackendDied):
        _rollback(row.id)
    assert _load(RuntimeCanary, row.id).running_action == "rollback"  # the thread is gone

    # the next process: its startup sweep, then live turns — the route is the ledger's,
    # nothing of it lived in the process that died
    assert canary_svc.clear_stale_running_actions() == [row.id]
    stored = _load(RuntimeCanary, row.id)
    assert stored.status == "running"
    assert stored.error == "rollback: interrupted by a backend restart — retry the action"
    assert _load(Agent, agent_id).version == "1"
    assert _everyone(data, agent_id, sticky, "after-the-restart") == ALL_STABLE

    monkeypatch.setattr(canary_svc.canary_infra, "mint_candidate_version", _mint("9"))
    _rollback(row.id)
    assert _load(RuntimeCanary, row.id).status == "rolled_back"
    assert _load(Agent, agent_id).version == "9"
    assert _everyone(data, agent_id, sticky, "after-the-retry") == ALL_DEFAULT


def test_a_session_that_was_on_the_candidate_is_served_and_labelled_as_control(
        data, monkeypatch):
    """The spans of a turn the stable endpoint served must not be attributed to the
    candidate's arm: once the split is stopped the route names control."""
    agent_id = _agent()
    row = _canary(agent_id, ramp_stage=2)
    sticky = _sticky_sessions(data, agent_id)
    monkeypatch.setattr(canary_svc.canary_infra, "mint_candidate_version",
                        _mint(fail=RuntimeError("no version")))
    _rollback(row.id)
    call = _turn(data, agent_id, sticky["T1"])
    assert call["qualifier"] == STABLE
    assert "routing_experiment_variant_name=C" in call["baggage"]


def test_a_rollback_of_a_partial_setup_stays_on_the_stable_endpoint_until_it_is_done(
        data, monkeypatch):
    """Setup failed after the stable endpoint and before the split: there is no A/B row,
    and the same three moments hold."""
    agent_id = _agent()
    row = _canary(agent_id)
    db = SessionLocal()
    try:
        stored = db.get(RuntimeCanary, row.id)
        stored.artifacts = {
            "agent_meta": stored.artifacts["agent_meta"],
            "edited_spec": stored.artifacts["edited_spec"],
            "setup": {"runtime_id": "subject-abcdefghij", "stable_endpoint": STABLE,
                      "v_current": "1"},
            "rounds": [],
        }
        db.commit()
    finally:
        db.close()
    seen: dict = {}
    monkeypatch.setattr(
        canary_svc.canary_infra, "mint_candidate_version",
        _mint(seen=seen, observe=lambda: _served_by(data, agent_id, "d" * 40),
              fail=RuntimeError("upload failed")))
    _rollback(row.id)
    assert seen["during"] == STABLE
    assert _served_by(data, agent_id, "f" * 40) == STABLE  # after the failure

    monkeypatch.setattr(canary_svc.canary_infra, "mint_candidate_version", _mint("5"))
    _rollback(row.id)
    assert _load(RuntimeCanary, row.id).status == "rolled_back"
    assert _served_by(data, agent_id, "a" * 40) is DEFAULT


# ─── a rollback that began is finished, not abandoned ────────────────────────
def test_once_a_rollback_began_only_the_rollback_is_accepted(client, data, monkeypatch):
    agent_id = _agent()
    row = _canary(agent_id, ramp_stage=2, verdict=TREATMENT_WINS)
    monkeypatch.setattr(canary_svc.canary_infra, "mint_candidate_version",
                        _mint(fail=RuntimeError("no version")))
    _rollback(row.id)

    # `complete` would hand production to DEFAULT without knowing what the interrupted
    # build left there; traffic / verdict / advance have no split to act on
    for body in ({"action": "traffic", "dataset_id": "d1"}, {"action": "verdict"},
                 {"action": "advance"}, {"action": "complete"}):
        res = client.post(f"/api/runtime-canaries/{row.id}/action", json=body)
        assert res.status_code == 409, (body, res.text)
        assert res.json()["code"] == "canary.stage_not_ready", (body, res.text)
        assert "retry the rollback" in res.json()["message"]
    res = client.post(f"/api/runtime-canaries/{row.id}/action", json={"action": "cleanup"})
    assert res.status_code == 409 and res.json()["code"] == "canary.cleanup_requires_decision"
    assert _load(RuntimeCanary, row.id).status == "running"
    assert _served_by(data, agent_id, "r" * 40) == STABLE

    # the canary still owns the agent's traffic: no second canary is set up on a runtime
    # whose DEFAULT is the rejected candidate
    other = _canary(agent_id)
    db = SessionLocal()
    try:
        stored = db.get(RuntimeCanary, other.id)
        stored.artifacts = {k: v for k, v in stored.artifacts.items()
                            if k not in ("setup", "abtest")}
        db.commit()
    finally:
        db.close()
    with pytest.raises(AppError) as busy:
        canary_svc.assert_setup_available(other.id)
    assert busy.value.code == "canary.agent_busy"

    # the action thread's own read says the same (a request that slipped past the route)
    with pytest.raises(AppError) as late:
        canary_svc.act_complete(row.id, lambda m: None, allow_non_significant=False)
    assert late.value.code == "canary.stage_not_ready" and late.value.status_code == 409
    assert _load(RuntimeCanary, row.id).status == "running"
    assert _load(Agent, agent_id).version == "1"

    monkeypatch.setattr(canary_svc.canary_infra, "mint_candidate_version", _mint("4"))
    res = client.post(f"/api/runtime-canaries/{row.id}/action", json={"action": "rollback"})
    assert res.status_code == 202, res.text
    assert _load(RuntimeCanary, row.id).status == "rolled_back"


# ─── DEFAULT must be on the restore version before it is handed production ───
REAL_WAIT_DEFAULT_SERVES = canary_svc.canary_infra.wait_default_serves
RECORDED_DEFAULT = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "seams" / "agentcore-runtime"
     / "get_runtime_endpoint_default_ready.json").read_text(encoding="utf-8"))["response_or_error"]


def _runtime_on(monkeypatch, version: str) -> MagicMock:
    """A control plane whose runtime's newest version is ``version`` (what a retry reads
    before it waits again for a restore version it published)."""
    control = MagicMock()
    control.get_agent_runtime.return_value = {"agentRuntimeVersion": version,
                                              "status": "READY"}
    monkeypatch.setattr(canary_svc, "control_client", lambda ws=None: control)
    return control


def _control_plane(monkeypatch, default_endpoint) -> MagicMock:
    """The real wait on DEFAULT, against a control plane whose `GetAgentRuntimeEndpoint` is
    ``default_endpoint(**request)``; the wait's clock runs 100 s per read."""
    control = _runtime_on(monkeypatch, "7")
    control.get_agent_runtime_endpoint.side_effect = default_endpoint
    monkeypatch.setattr(canary_svc.canary_infra, "wait_default_serves", REAL_WAIT_DEFAULT_SERVES)
    monkeypatch.setattr(canary_svc.canary_infra, "_sleep", lambda _s: None)
    clock = iter(range(0, 1_000_000, 100))
    monkeypatch.setattr(canary_svc.canary_infra, "time",
                        SimpleNamespace(monotonic=lambda: next(clock)))
    return control


def test_a_runtime_that_is_ready_while_default_is_not_on_the_restore_version_stays_pinned(
        data, monkeypatch):
    """`UpdateAgentRuntime` moves DEFAULT, but DEFAULT has a status of its own. The build
    being READY is not enough: releasing then would send everybody to a DEFAULT that may
    still serve the candidate. The endpoint's answers are the recorded one (a real runtime,
    settled) with the values of an update that has not finished."""
    agent_id = _agent()
    row = _canary(agent_id)
    sticky = _sticky_sessions(data, agent_id)
    monkeypatch.setattr(canary_svc.canary_infra, "mint_candidate_version", _mint("7"))
    asked: list[dict] = []
    routes: list[dict] = []
    progress: list[dict] = []
    real_update = canary_svc._update

    def keeping_progress(canary_id, **fields):
        if fields.get("progress_detail"):
            progress.append(fields["progress_detail"])
        return real_update(canary_id, **fields)

    monkeypatch.setattr(canary_svc, "_update", keeping_progress)

    def still_on_the_candidate(**request):
        asked.append(request)
        routes.append(_everyone(data, agent_id, sticky, f"default-read-{len(asked)}"))
        return {**RECORDED_DEFAULT, "status": "UPDATING", "liveVersion": "2",
                "targetVersion": "7"}

    _control_plane(monkeypatch, still_on_the_candidate)
    _rollback(row.id)

    # waited to the deadline, on the restored version's runtime, pinned at every read
    assert len(asked) > 1 and routes == [ALL_STABLE] * len(asked)
    assert {tuple(sorted(r.items())) for r in asked} == {
        (("agentRuntimeId", "subject-abcdefghij"), ("endpointName", "DEFAULT"))}
    # the operator's page was told what DEFAULT is doing and what is awaited
    assert {"code": "default_endpoint_status",
            "params": {"status": "UPDATING", "live_version": "2", "version": "7"}} in progress
    stored = _load(RuntimeCanary, row.id)
    assert stored.status == "running" and "rollback" not in stored.artifacts
    assert stored.error == (
        "rollback: TimeoutError: endpoint DEFAULT on subject-abcdefghij is UPDATING "
        "(version 2, moving to 7), not READY on version 7, after 600s")
    # what the failed wait saw is kept (the error text names the last state only)
    assert [(o["status"], o["live_version"], o["target_version"])
            for o in stored.artifacts["default_endpoint_seen"]] == [("UPDATING", "2", "7")]
    assert _load(Agent, agent_id).version == "1"
    assert _everyone(data, agent_id, sticky, "after-the-timeout") == ALL_STABLE

    # the retry publishes nothing (a publish would start DEFAULT's move again): it waits for
    # version 7. DEFAULT is seen moving, then settled on it — the recorded shape, no target.
    # What was seen is kept on the canary: the progress line is not.
    monkeypatch.setattr(canary_svc.canary_infra, "mint_candidate_version",
                        _mint(fail=AssertionError("published again")))
    answers = iter([
        {**RECORDED_DEFAULT, "status": "UPDATING", "liveVersion": "2", "targetVersion": "7"},
        {**RECORDED_DEFAULT, "liveVersion": "7"}])
    control = _control_plane(monkeypatch, lambda **request: next(answers))
    _rollback(row.id)
    assert control.get_agent_runtime_endpoint.call_count == 2
    stored = _load(RuntimeCanary, row.id)
    assert stored.error is None and stored.status == "rolled_back"
    seen = stored.artifacts["rollback"]["default_endpoint"]
    assert [(o["status"], o["live_version"], o["target_version"]) for o in seen] == [
        ("UPDATING", "2", "7"), ("READY", "7", None)]
    assert all(o["seen_at"] for o in seen)
    assert _load(Agent, agent_id).version == "7"
    assert _everyone(data, agent_id, sticky, "after-the-retry") == ALL_DEFAULT


def test_a_note_that_cannot_be_written_does_not_replace_the_waits_own_error(data, monkeypatch):
    """What DEFAULT was seen doing is a note for whoever looks into a failed wait. When the
    note cannot be written the operator still reads why the rollback failed, not why the
    note did."""
    agent_id = _agent()
    row = _canary(agent_id)
    monkeypatch.setattr(canary_svc.canary_infra, "mint_candidate_version", _mint("7"))
    _control_plane(monkeypatch, lambda **request: {
        **RECORDED_DEFAULT, "status": "UPDATING", "liveVersion": "2", "targetVersion": "7"})
    real_update = canary_svc._update

    def no_note(canary_id, **fields):
        if "default_endpoint_seen" in (fields.get("artifact") or {}):
            raise RuntimeError("the ledger cannot be written")
        return real_update(canary_id, **fields)

    monkeypatch.setattr(canary_svc, "_update", no_note)
    _rollback(row.id)

    stored = _load(RuntimeCanary, row.id)
    assert stored.error == (
        "rollback: TimeoutError: endpoint DEFAULT on subject-abcdefghij is UPDATING "
        "(version 2, moving to 7), not READY on version 7, after 600s")
    assert stored.status == "running" and "default_endpoint_seen" not in stored.artifacts
    assert _served_by(data, agent_id, "n" * 40) == STABLE


# ─── the decision and the release of production are one write ────────────────
def _with_setup_version(canary_id: str, version: str) -> None:
    """The ledger version setup recorded: a version that moved alone is `canary.stale_base`."""
    db = SessionLocal()
    try:
        stored = db.get(RuntimeCanary, canary_id)
        stored.artifacts = {**stored.artifacts,
                            "setup": {**stored.artifacts["setup"], "agent_version": version}}
        db.commit()
    finally:
        db.close()


def _snapshots(agent_id: str) -> int:
    db = SessionLocal()
    try:
        return db.query(SpecSnapshot).filter_by(agent_id=agent_id).count()
    finally:
        db.close()


@pytest.mark.parametrize("failing", ["record_snapshot", "_mark_minted_version_applied"])
def test_a_rollback_whose_last_write_fails_has_recorded_nothing(data, monkeypatch, failing):
    """The restored version, its snapshot and `rolled_back` are one commit. A failure in any
    part of it — after `rolled_back` is staged, too — leaves the canary as it was: still
    `running` on the stable endpoint and still able to roll back. (`rolled_back` alone would
    hand production to DEFAULT beside a ledger naming the old version, for good; a ledger
    version alone would make every retry `canary.stale_base`.)"""
    agent_id = _agent()
    row = _canary(agent_id)
    _with_setup_version(row.id, "1")
    sticky = _sticky_sessions(data, agent_id)
    monkeypatch.setattr(canary_svc.canary_infra, "mint_candidate_version", _mint("7"))

    def boom(*args, **kwargs):
        raise RuntimeError(f"{failing} failed")

    target = canary_svc.snapshots if failing == "record_snapshot" else canary_svc
    with monkeypatch.context() as broken:
        broken.setattr(target, failing, boom)
        _rollback(row.id)
    stored = _load(RuntimeCanary, row.id)
    assert stored.status == "running" and "rollback" not in stored.artifacts
    assert stored.error == f"rollback: RuntimeError: {failing} failed"
    assert _load(Agent, agent_id).version == "1" and _snapshots(agent_id) == 0
    assert _everyone(data, agent_id, sticky, "after-the-failed-write") == ALL_STABLE

    # the retry records the version that was published and DEFAULT is on: it builds nothing
    _runtime_on(monkeypatch, "7")
    monkeypatch.setattr(canary_svc.canary_infra, "mint_candidate_version",
                        _mint(fail=AssertionError("published again")))
    _rollback(row.id)
    stored = _load(RuntimeCanary, row.id)
    assert stored.error is None and stored.status == "rolled_back"
    assert stored.artifacts["rollback"]["restored_version"] == "7"
    assert _load(Agent, agent_id).version == "7" and _snapshots(agent_id) == 1


def test_a_rollback_whose_agent_row_is_gone_at_the_end_is_still_recorded(data, monkeypatch):
    """The agent's ledger row went while the restore version was built. There is no version
    left to record, and the canary still ends: `rolled_back`, with nothing routed any more
    to an endpoint of a runtime the ledger no longer keeps."""
    agent_id = _agent()
    row = _canary(agent_id)

    def the_row_goes() -> None:
        db = SessionLocal()
        try:
            db.delete(db.get(Agent, agent_id))
            db.commit()
        finally:
            db.close()

    monkeypatch.setattr(canary_svc.canary_infra, "mint_candidate_version",
                        _mint("7", seen={}, observe=the_row_goes))
    _rollback(row.id)

    stored = _load(RuntimeCanary, row.id)
    assert stored.error is None and stored.status == "rolled_back"
    assert stored.artifacts["rollback"]["restored_version"] == "7"
    assert _snapshots(agent_id) == 0
    db = SessionLocal()
    try:
        assert routing.active_owner(db, agent_id) is None
    finally:
        db.close()


def test_a_split_stopped_in_a_failed_promotion_is_ended_by_a_rollback(
        client, data, monkeypatch):
    """A row that is `running` + `STOPPED` with a `complete:` error, while the ledger still
    names the old version: a split stopped before a ledger write that failed. The row is
    read as a rollback that began: every session on the stable endpoint, `complete`
    refused, the rollback ends it."""
    agent_id = _agent()
    row = _canary(agent_id, ramp_stage=2, verdict=TREATMENT_WINS)
    db = SessionLocal()
    try:
        stored = db.get(RuntimeCanary, row.id)
        stored.artifacts = {**stored.artifacts, "abtest": {
            **stored.artifacts["abtest"], "execution_status": routing.STOPPED}}
        stored.error = "complete: RuntimeError: the ledger write failed"
        db.commit()
    finally:
        db.close()

    assert _served_by(data, agent_id, "o" * 40) == STABLE
    res = client.post(f"/api/runtime-canaries/{row.id}/action", json={"action": "complete"})
    assert (res.status_code, res.json()["code"]) == (409, "canary.stage_not_ready"), res.text
    assert _load(Agent, agent_id).version == "1"

    monkeypatch.setattr(canary_svc.canary_infra, "mint_candidate_version", _mint("7"))
    res = client.post(f"/api/runtime-canaries/{row.id}/action", json={"action": "rollback"})
    assert res.status_code == 202, res.text
    stored = _load(RuntimeCanary, row.id)
    assert stored.error is None and stored.status == "rolled_back"
    assert _load(Agent, agent_id).version == "7"
    assert _served_by(data, agent_id, "p" * 40) is DEFAULT


def test_rollback_releases_production_in_the_commit_that_records_the_restored_version(
        data, monkeypatch):
    agent_id = _agent()
    row = _canary(agent_id)
    sticky = _sticky_sessions(data, agent_id)
    monkeypatch.setattr(canary_svc.canary_infra, "mint_candidate_version", _mint("7"))
    seen: dict = {}
    real = canary_svc._mark_minted_version_applied

    def observing(db, agent, snapshot, package, *, canary_id):
        # the last step before the commit: another session still reads a running canary
        # (sessions that have their assignment — a turn that only reads the ledger)
        seen["before the commit"] = (
            _served_by(data, agent_id, sticky["C"]), _served_by(data, agent_id, sticky["T1"]),
            _load(RuntimeCanary, row.id).status, _load(Agent, agent_id).version)
        return real(db, agent, snapshot, package, canary_id=canary_id)

    monkeypatch.setattr(canary_svc, "_mark_minted_version_applied", observing)
    _rollback(row.id)

    assert seen["before the commit"] == (STABLE, STABLE, "running", "1")
    stored = _load(RuntimeCanary, row.id)
    assert stored.error is None and stored.status == "rolled_back"
    assert stored.artifacts["rollback"]["restored_version"] == "7"
    assert _load(Agent, agent_id).version == "7" and _snapshots(agent_id) == 1
    assert _everyone(data, agent_id, sticky, "after-the-commit") == ALL_DEFAULT


def test_a_complete_that_fails_changes_no_route(data, monkeypatch):
    """`complete` ends the split in the commit that records the candidate as production: a
    failure before that commit leaves the split running, not a `running` canary whose every
    session is on DEFAULT."""
    agent_id = _agent()
    row = _canary(agent_id, ramp_stage=2, verdict=TREATMENT_WINS)
    sticky = _sticky_sessions(data, agent_id)

    def no_snapshot(*args, **kwargs):
        raise RuntimeError("the snapshot could not be written")

    monkeypatch.setattr(canary_svc.snapshots, "record_snapshot", no_snapshot)
    with pytest.raises(RuntimeError, match="snapshot"):
        canary_svc.act_complete(row.id, lambda m: None, allow_non_significant=False)

    stored = _load(RuntimeCanary, row.id)
    assert stored.status == "running"
    assert stored.artifacts["abtest"]["execution_status"] == "RUNNING"
    agent = _load(Agent, agent_id)
    assert agent.version == "1" and agent.spec["system_prompt"] == "orig"
    assert _served_by(data, agent_id, sticky["C"]) == STABLE
    assert _served_by(data, agent_id, sticky["T1"]) == TREATMENT


def test_complete_releases_production_in_the_commit_that_records_the_candidate(
        data, monkeypatch):
    agent_id = _agent()
    row = _canary(agent_id, ramp_stage=2, verdict=TREATMENT_WINS)
    sticky = _sticky_sessions(data, agent_id)
    seen: dict = {}
    real = canary_svc._mark_minted_version_applied

    def observing(db, agent, snapshot, package, *, canary_id):
        # the last step before the commit: another session still reads the split
        seen["before the commit"] = (
            _served_by(data, agent_id, sticky["C"]), _served_by(data, agent_id, sticky["T1"]),
            _load(RuntimeCanary, row.id).status, _load(Agent, agent_id).version)
        return real(db, agent, snapshot, package, canary_id=canary_id)

    monkeypatch.setattr(canary_svc, "_mark_minted_version_applied", observing)
    result = canary_svc.act_complete(row.id, lambda m: None, allow_non_significant=False)

    assert seen["before the commit"] == (STABLE, TREATMENT, "running", "1")
    assert result["ab_test_status"] == "STOPPED"
    stored = _load(RuntimeCanary, row.id)
    assert stored.status == "completed"
    assert stored.artifacts["abtest"]["execution_status"] == "STOPPED"
    assert stored.artifacts["complete"]["promoted_version"] == "2"
    assert _load(Agent, agent_id).version == "2"
    assert _everyone(data, agent_id, sticky, "after-complete") == ALL_DEFAULT


# ─── the rule itself ─────────────────────────────────────────────────────────
def test_a_running_canary_with_a_stopped_split_owns_the_agent_and_names_only_stable():
    agent_id = _agent()
    row = _canary(agent_id)
    canary_svc.set_ab_execution_status(row.id, routing.STOPPED)
    db = SessionLocal()
    try:
        owner = routing.active_owner(db, agent_id)
        assert owner is not None and owner.id == row.id
        assert owner.execution_status == routing.STOPPED
        assert {arm.qualifier for arm in owner.arms} == {STABLE}
        assert owner.weights == {"C": 100, "T1": 0}
        # a replay planned now is control's as well
        planned = routing.assign_batch(owner, [f"replay-{i}" + "p" * 30 for i in range(50)],
                                       db=db)
    finally:
        db.close()
    assert {(a["arm"], a["qualifier"]) for a in planned.values()} == {("C", STABLE)}


def test_a_rollback_that_cannot_read_the_agents_spec_has_not_stopped_the_split(
        data, monkeypatch):
    """Everything that can refuse the rollback runs before the stop: a canary whose rollback
    cannot even start keeps its split (and `complete`) instead of being locked into a
    rollback that can never succeed."""
    agent_id = _agent()
    row = _canary(agent_id, ramp_stage=2, verdict=TREATMENT_WINS)
    sticky = _sticky_sessions(data, agent_id)
    db = SessionLocal()
    try:
        db.get(Agent, agent_id).spec = {"name": "subject", "method": "no-such-method"}
        db.commit()
    finally:
        db.close()
    monkeypatch.setattr(canary_svc.canary_infra, "mint_candidate_version", _mint("7"))
    _rollback(row.id)

    stored = _load(RuntimeCanary, row.id)
    assert stored.error.startswith("rollback: ValidationError")
    assert stored.status == "running"
    assert stored.artifacts["abtest"]["execution_status"] == "RUNNING"
    assert not canary_svc.rollback_began(stored)
    assert _served_by(data, agent_id, sticky["T1"]) == TREATMENT
