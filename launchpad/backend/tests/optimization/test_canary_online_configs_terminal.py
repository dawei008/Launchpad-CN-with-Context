"""a finished canary's per-arm online configs stop judging traffic.

``act_setup`` creates two ENABLED experiment-owned configs (``can_<id8>_oec`` / ``_oet``).
Stopping the A/B row alone would leave them ENABLED, and the scheduler sampling and judging
the agent's traffic for an experiment that is over. Complete and cleanup set the
canary's configs to DISABLED in the same commit as the status change; a rollback does it in
the commit that stops the split (the experiment is over from there on, and with every
session on the stable endpoint the control arm's config would judge all of production for
as long as the restore build takes or stays failed). Complete and rollback keep the rows;
cleanup still deletes them, and if the delete fails the configs it leaves are DISABLED.
Another canary's configs and a user's agent config are never touched.
"""

from unittest.mock import MagicMock

import pytest
from sqlalchemy import select

import app.optimization.canary_service as canary_svc
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.errors import AppError
from app.evaluation import online
from app.evaluation.models import OnlineEvalConfig
from app.schemas.agent import AgentSpec
from tests.optimization.test_runtime_canaries import (
    _abtest_artifact,
    _agent,
    _live_artifacts,
    _mk_canary,
    _persist_agents,
    _reload,
    _round,
    _setup_artifact,
)


def _config(name: str, *, agent_id: str = "a1", status: str = "ENABLED") -> str:
    db = SessionLocal()
    try:
        row = OnlineEvalConfig(
            workspace_id=DEFAULT_WORKSPACE_ID, agent_id=agent_id, agent_name="subject",
            config_id=f"id-{name}", config_arn=f"arn:{name}", name=name,
            service_name="svc", log_group="/lg", execution_status=status, status="ACTIVE",
        )
        db.add(row)
        db.commit()
        return row.config_id
    finally:
        db.close()


def _statuses() -> dict[str, str]:
    db = SessionLocal()
    try:
        return {r.name: r.execution_status for r in db.scalars(select(OnlineEvalConfig))}
    finally:
        db.close()


def _arms(canary_id: str) -> tuple[str, str]:
    tag = canary_id[:8]
    _config(f"can_{tag}_oec")
    _config(f"can_{tag}_oet")
    return f"can_{tag}_oec", f"can_{tag}_oet"


def _bystanders() -> None:
    _config("can_zzzzzzzz_oec")  # another canary, still running
    _config("hr-helpdesk-online")  # the user's own agent config


BYSTANDERS = {"can_zzzzzzzz_oec": "ENABLED", "hr-helpdesk-online": "ENABLED"}


def test_complete_disables_the_canarys_arm_configs_and_keeps_them(monkeypatch):
    spec = AgentSpec(name="subject", method="zip_runtime", system_prompt="orig").model_dump()
    (agent_id,) = _persist_agents(_agent("subject", spec=spec))
    row = _mk_canary(agent_id=agent_id, artifacts={
        "agent_meta": {"id": agent_id}, "edited_spec": spec,
        "setup": _setup_artifact(ramp_stage=2), "abtest": _abtest_artifact(ramp_stage=2),
        "rounds": [_round(2, verdict={"verdict": "treatment-wins", "significant": True})],
    })
    oec, oet = _arms(row.id)
    _bystanders()
    monkeypatch.setattr(canary_svc, "control_client", MagicMock)

    canary_svc.act_complete(row.id, lambda _m: None, allow_non_significant=False)

    assert _reload(row.id).status == "completed"
    assert _statuses() == {oec: "DISABLED", oet: "DISABLED", **BYSTANDERS}


def test_rollback_disables_the_canarys_arm_configs_and_keeps_them(monkeypatch):
    spec = AgentSpec(name="subject", method="zip_runtime", system_prompt="orig").model_dump()
    (agent_id,) = _persist_agents(_agent("subject", spec=spec))
    row = _mk_canary(agent_id=agent_id, artifacts={
        "agent_meta": {"id": agent_id}, "edited_spec": {}, "setup": _setup_artifact(),
        "abtest": _abtest_artifact(), "rounds": []})
    oec, oet = _arms(row.id)
    _bystanders()
    monkeypatch.setattr(canary_svc, "control_client", MagicMock)
    monkeypatch.setattr(canary_svc.canary_infra, "mint_candidate_version",
                        lambda **kw: ("1", "9", "agents/subject/canary/x.zip"))
    monkeypatch.setattr(canary_svc.canary_infra, "wait_default_serves", lambda *a, **kw: [])

    canary_svc.act_rollback(row.id, lambda _m: None)

    assert _reload(row.id).status == "rolled_back"
    assert _statuses() == {oec: "DISABLED", oet: "DISABLED", **BYSTANDERS}


def test_a_rollback_of_a_setup_without_a_split_disables_the_arm_configs_when_it_ends(
        monkeypatch):
    """Setup failed after the arm configs and before the A/B row. There is no split whose
    stop would turn the configs off, so the write that ends the canary is the only one that
    does."""
    spec = AgentSpec(name="subject", method="zip_runtime", system_prompt="orig").model_dump()
    (agent_id,) = _persist_agents(_agent("subject", spec=spec))
    row = _mk_canary(agent_id=agent_id, artifacts={
        "agent_meta": {"id": agent_id}, "edited_spec": {}, "rounds": [],
        "setup": {"runtime_id": "subject-res", "stable_endpoint": "stablecan",
                  "v_current": "1"}})
    oec, oet = _arms(row.id)
    _bystanders()
    monkeypatch.setattr(canary_svc, "control_client", MagicMock)
    monkeypatch.setattr(canary_svc.canary_infra, "mint_candidate_version",
                        lambda **kw: ("1", "9", "agents/subject/canary/x.zip"))
    monkeypatch.setattr(canary_svc.canary_infra, "wait_default_serves", lambda *a, **kw: [])

    canary_svc.act_rollback(row.id, lambda _m: None)

    assert _reload(row.id).status == "rolled_back"
    assert _statuses() == {oec: "DISABLED", oet: "DISABLED", **BYSTANDERS}


def test_a_rollback_whose_restore_build_fails_has_stopped_the_arm_configs(monkeypatch):
    # the disable rides the commit that stops the split: the canary stays `running`, on the
    # stable endpoint, and nothing judges that traffic as an experiment any more
    spec = AgentSpec(name="subject", method="zip_runtime", system_prompt="orig").model_dump()
    (agent_id,) = _persist_agents(_agent("subject", spec=spec))
    row = _mk_canary(agent_id=agent_id, artifacts={
        "agent_meta": {"id": agent_id}, "edited_spec": {}, "setup": _setup_artifact(),
        "abtest": _abtest_artifact(), "rounds": []})
    oec, oet = _arms(row.id)
    _bystanders()
    monkeypatch.setattr(canary_svc, "control_client", MagicMock)

    def boom(**_kw):
        raise RuntimeError("mint failed")

    monkeypatch.setattr(canary_svc.canary_infra, "mint_candidate_version", boom)
    with pytest.raises(RuntimeError, match="mint failed"):
        canary_svc.act_rollback(row.id, lambda _m: None)
    stored = _reload(row.id)
    assert stored.status == "running"
    assert stored.artifacts["abtest"]["execution_status"] == "STOPPED"
    assert _statuses() == {oec: "DISABLED", oet: "DISABLED", **BYSTANDERS}


def test_a_retried_rollback_stops_the_arm_configs_still_enabled_under_a_stopped_split(monkeypatch):
    # a row whose split is STOPPED while its arm configs are ENABLED is not left judging
    # all of production until the retry succeeds
    spec = AgentSpec(name="subject", method="zip_runtime", system_prompt="orig").model_dump()
    (agent_id,) = _persist_agents(_agent("subject", spec=spec))
    row = _mk_canary(agent_id=agent_id, artifacts={
        "agent_meta": {"id": agent_id}, "edited_spec": {}, "setup": _setup_artifact(),
        "abtest": _abtest_artifact(execution_status="STOPPED"), "rounds": []})
    oec, oet = _arms(row.id)
    monkeypatch.setattr(canary_svc, "control_client", MagicMock)

    def boom(**_kw):
        raise RuntimeError("mint failed")

    monkeypatch.setattr(canary_svc.canary_infra, "mint_candidate_version", boom)
    with pytest.raises(RuntimeError, match="mint failed"):
        canary_svc.act_rollback(row.id, lambda _m: None)
    assert _reload(row.id).status == "running"
    assert _statuses() == {oec: "DISABLED", oet: "DISABLED"}


def test_a_rollback_refused_before_its_stop_leaves_the_configs_as_they_were(monkeypatch):
    # a transition that fails before its first write changes nothing
    spec = AgentSpec(name="subject", method="zip_runtime", system_prompt="orig").model_dump()
    agent = _agent("subject", spec=spec)
    agent.version = "5"  # re-published since the canary's setup recorded version 1
    (agent_id,) = _persist_agents(agent)
    row = _mk_canary(agent_id=agent_id, artifacts={
        "agent_meta": {"id": agent_id}, "edited_spec": {},
        "setup": {**_setup_artifact(), "agent_version": "1"},
        "abtest": _abtest_artifact(), "rounds": []})
    oec, oet = _arms(row.id)
    monkeypatch.setattr(canary_svc, "control_client", MagicMock)

    with pytest.raises(AppError) as exc:
        canary_svc.act_rollback(row.id, lambda _m: None)
    assert exc.value.code == "canary.stale_base"
    stored = _reload(row.id)
    assert stored.status == "running"
    assert stored.artifacts["abtest"]["execution_status"] == "RUNNING"
    assert _statuses() == {oec: "ENABLED", oet: "ENABLED"}


def test_cleanup_whose_delete_fails_leaves_the_configs_disabled(monkeypatch):
    row = _mk_canary(artifacts=_live_artifacts())
    oec, oet = _arms(row.id)
    _bystanders()

    def refuse(*_a, **_kw):
        raise RuntimeError("ledger locked")

    monkeypatch.setattr(online, "delete_for_owner", refuse)
    monkeypatch.setattr(canary_svc.canary_infra, "delete_endpoint_quiet", lambda c, **kw: None)
    monkeypatch.setattr(canary_svc.canary_infra, "wait_endpoints_gone", lambda c, **kw: [])
    monkeypatch.setattr(canary_svc, "control_client", MagicMock)

    results = canary_svc.act_cleanup(row.id, lambda _m: None)

    skipped = [r for r in results if r["category"].startswith("online-eval:")]
    assert skipped and all(r["status"] == "skipped" and "DISABLED" in r["detail"]
                           for r in skipped)
    assert _reload(row.id).status == "cleaned"
    assert _statuses() == {oec: "DISABLED", oet: "DISABLED", **BYSTANDERS}


def test_cleanup_still_deletes_the_configs(monkeypatch):
    row = _mk_canary(artifacts=_live_artifacts())
    _arms(row.id)
    _bystanders()
    monkeypatch.setattr(canary_svc.canary_infra, "delete_endpoint_quiet", lambda c, **kw: None)
    monkeypatch.setattr(canary_svc.canary_infra, "wait_endpoints_gone", lambda c, **kw: [])
    monkeypatch.setattr(canary_svc, "control_client", MagicMock)

    canary_svc.act_cleanup(row.id, lambda _m: None)

    assert _statuses() == BYSTANDERS


def test_disable_for_owner_on_the_callers_session_waits_for_its_commit():
    oec, oet = _arms("cafebabe-0000")
    ws = type("Ws", (), {"id": DEFAULT_WORKSPACE_ID})()
    db = SessionLocal()
    try:
        assert sorted(online.disable_for_owner(ws, "cafebabe-0000", db=db)) == [
            f"id-{oec}", f"id-{oet}"]
        db.rollback()
    finally:
        db.close()
    assert _statuses() == {oec: "ENABLED", oet: "ENABLED"}
    assert sorted(online.disable_for_owner(ws, "cafebabe-0000")) == [f"id-{oec}", f"id-{oet}"]
    assert _statuses() == {oec: "DISABLED", oet: "DISABLED"}
    assert online.disable_for_owner(ws, "cafebabe-0000") == []  # already disabled
