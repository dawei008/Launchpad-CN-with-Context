# ruff: noqa: F811 — pytest fixtures are imported explicitly from test_canary_policy_parity
"""Who publishes a version does not decide what it is made of.

A package assembled beside the deploy stages can leave the principal carrier out: a
promoted candidate and a rollback's restore version then call the Gateway without the
asker's identity (every data tool call refused ``coa_identity_required:no_principal``)
until the next ordinary deploy, while the agent's row says the live version carries it;
the attachment contract of the new live version goes unrecorded as well, so native
attachments go off too.

Here a re-publish is run through the REAL stages (generate, package, deploy) and a canary's
versions through the REAL mint — fake pip, fake S3, a stub control plane — and compared item
by item: every file of the zip, every argument of ``UpdateAgentRuntime``, and what the
agent's row says once the version is production.
"""

from __future__ import annotations

import copy
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import app.optimization.canary_service as canary_svc
from app.core.db import SessionLocal
from app.deployer import harness_local, version_build
from app.deployer import zip_runtime as zr
from app.deployer.pipeline import StageContext, create_deployment, get_method
from app.deployer.zip_runtime import _generate_code
from app.models.ledger import Agent, Deployment, Job
from app.models.policy import PolicyChange
from app.schemas.agent import AgentSpec
from app.services import policy_enforcement, snapshots
from app.services.attachments import attachment_capability
from app.services.harness_convert import PRINCIPAL_MODULE_NAME
from app.templates.principal_support import INJECT_SNIPPET
from tests.optimization.test_canary_policy_parity import (  # noqa: F401 — fixtures
    LIVE_ROLE,
    METHODS,
    WS,
    _control,
    _deployed_agent,
    _fake_pip,
    _interceptor,
    _mint,
    _publish_hr_policies,
    _spec_for,
    engine,
    s3,
    workspace,
)
from tests.optimization.test_runtime_canaries import (
    _abtest_artifact,
    _mk_canary,
    _reload_agent,
    _round,
    _setup_artifact,
)

# what differs between two publishes of one spec by construction: where the zip was put
ARTIFACT_KEY = ("agentRuntimeArtifact", "codeConfiguration", "code", "s3", "prefix")


def _files(zip_path: str | Path) -> dict[str, bytes]:
    with zipfile.ZipFile(zip_path) as zf:
        return {name: zf.read(name) for name in sorted(zf.namelist())}


def _without_key(update: dict) -> dict:
    out = copy.deepcopy(update)
    node = out
    for part in ARTIFACT_KEY[:-1]:
        node = node[part]
    assert node.pop(ARTIFACT_KEY[-1])
    return out


def _deploy(agent_id: str, workspace, tmp_path, monkeypatch, s3):
    """A re-publish of the agent's ledger spec through the method's own stages;
    ``(zip files, UpdateAgentRuntime arguments)``."""
    control = _control(v_current="3", v_candidate="4")
    monkeypatch.setattr(zr, "control_client", lambda _ws=None: control)
    real_build_zip = zr.build_zip
    monkeypatch.setattr(
        zr, "build_zip",
        lambda *a, **kw: real_build_zip(*a, **{**kw, "pip_runner": _fake_pip}))
    monkeypatch.setattr(zr, "build_dir_for", lambda name: tmp_path / "deploy" / name)
    uploaded: dict[str, dict[str, bytes]] = {}
    monkeypatch.setattr(s3, "upload_file", lambda path, _bucket, key: uploaded.update(
        {key: _files(path)}), raising=False)
    with SessionLocal() as db:
        agent = db.get(Agent, agent_id)
        deployment, job = create_deployment(db, agent, mode="update")
        ctx = StageContext(agent.id, deployment.id, job.id, workspace=workspace)
    ctx.scratch.update({"mode": "update", "execution_role_arn": LIVE_ROLE})
    stages = get_method(_reload_agent(agent_id).method)
    for name in ("generate", "package", "deploy"):
        stages[name](ctx, _reload_agent(agent_id))
    with SessionLocal() as db:  # the job is over: it does not own the agent any more
        db.get(Job, job.id).status = db.get(Deployment, deployment.id).status = "succeeded"
        db.commit()
    [files] = uploaded.values()
    return files, control.update_agent_runtime.call_args.kwargs


def _row_says(agent_id: str) -> dict:
    """What the agent's row says about its live version, without what names the publish."""
    agent = _reload_agent(agent_id)
    applied = {k: v for k, v in (agent.policy_applied or {}).items()
               if k not in ("applied_at", "job_id")}
    return {
        "policy_applied": applied,
        "attachments_are_the_live_versions": agent.attachment_version == agent.version,
        "attachment_reason": attachment_capability(agent)["reason_code"],
        "carrier_flag": policy_enforcement.carrier_flag(agent),
        "inbound_auth": (agent.inbound_auth_mode, agent.inbound_auth_config),
        "spec": agent.spec,
    }


def _governed(monkeypatch, workspace, method: str) -> str:
    """An active agent with Gateway tools in a workspace whose interceptor is on: a deploy
    of it renders the principal carrier."""
    agent_id = _deployed_agent(method, carrier=True)
    with SessionLocal() as db:
        agent = db.get(Agent, agent_id)
        agent.arn = "arn:aws-cn:bedrock-agentcore:cn-northwest-1:111122223333:runtime/rt-1"
        db.commit()
    _publish_hr_policies(workspace)
    _interceptor(monkeypatch, True)
    return agent_id


def _real_mint(monkeypatch, tmp_path, minted: list[str]):
    """``act_setup`` / ``act_rollback`` run the real mint, with its test seams filled in."""
    real = canary_svc.canary_infra.mint_candidate_version

    def mint(**kw):
        return real(**kw, pip_runner=_fake_pip, build_root=tmp_path / kw["role"],
                    uploader=lambda local, _bucket, _key: minted.append(local))

    monkeypatch.setattr(canary_svc.canary_infra, "mint_candidate_version", mint)


# ── the package ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("role", ["candidate", "restore"])
@pytest.mark.parametrize("method", METHODS)
def test_a_minted_version_renders_the_principal_carrier_a_deploy_would(
    method, role, monkeypatch, engine, s3, workspace, tmp_path,
):
    """The package the mint renders carries the principal carrier."""
    agent_id = _deployed_agent(method, carrier=True)
    _publish_hr_policies(workspace)
    _interceptor(monkeypatch, True)
    spec = AgentSpec(**_spec_for(method))
    _, uploads, _ = _mint(agent_id, spec, workspace, tmp_path, role=role)
    files = _files(uploads[0][0])
    main_py = files["main.py"].decode("utf-8")
    if method == "harness":
        deployed = harness_local.render_harness_bundle(spec, workspace, principal_carrier=True)
        assert f"{PRINCIPAL_MODULE_NAME}.py" in files
        assert main_py == deployed.files["main.py"]
    else:
        assert main_py == _generate_code(spec, principal_carrier=True)[0]
        assert main_py != _generate_code(spec)[0]
    assert any(INJECT_SNIPPET.encode() in content for content in files.values())


@pytest.mark.parametrize("method", METHODS)
def test_a_rollbacks_restore_version_is_a_re_publish_of_the_same_spec_item_by_item(
    method, monkeypatch, engine, s3, workspace, tmp_path,
):
    """The version a rollback publishes and the version it goes back to — a deploy of the
    agent's unchanged spec — are the same zip and the same ``UpdateAgentRuntime`` call, but
    for the S3 key."""
    agent_id = _governed(monkeypatch, workspace, method)
    spec = AgentSpec(**_reload_agent(agent_id).spec)
    deployed_files, deployed_call = _deploy(agent_id, workspace, tmp_path, monkeypatch, s3)
    control, uploads, _ = _mint(agent_id, spec, workspace, tmp_path, role="restore")
    minted_files = _files(uploads[0][0])
    minted_call = control.update_agent_runtime.call_args.kwargs

    assert sorted(minted_files) == sorted(deployed_files)
    assert [n for n in minted_files if minted_files[n] != deployed_files[n]] == []
    assert _without_key(minted_call) == _without_key(deployed_call)
    # … and the comparison is about something: the package is the governed one
    assert any(INJECT_SNIPPET.encode() in content for content in deployed_files.values())
    assert minted_call["roleArn"] == LIVE_ROLE
    assert minted_call["environmentVariables"]["LAUNCHPAD_AGENT_ID"] == agent_id


@pytest.mark.parametrize("method", METHODS)
def test_a_candidate_is_a_deploy_of_the_edited_spec_item_by_item(
    method, monkeypatch, engine, s3, workspace, tmp_path,
):
    agent_id = _governed(monkeypatch, workspace, method)
    edited = AgentSpec(**{**_reload_agent(agent_id).spec, "system_prompt": "the candidate's"})
    control, uploads, _ = _mint(agent_id, edited, workspace, tmp_path, role="candidate")
    minted_files, minted_call = _files(uploads[0][0]), control.update_agent_runtime.call_args.kwargs

    with SessionLocal() as db:  # the same spec, published the ordinary way
        db.get(Agent, agent_id).spec = edited.model_dump()
        db.commit()
    deployed_files, deployed_call = _deploy(agent_id, workspace, tmp_path, monkeypatch, s3)

    assert [n for n in sorted({*minted_files, *deployed_files})
            if minted_files.get(n) != deployed_files.get(n)] == []
    assert _without_key(minted_call) == _without_key(deployed_call)


# ── what the row says once the version is production ────────────────────────


@pytest.mark.parametrize("method", METHODS)
def test_after_a_rollback_the_row_says_what_it_says_after_a_re_publish(
    method, monkeypatch, engine, s3, workspace, tmp_path,
):
    """Version aside, an agent a canary rolled back reads like the same agent re-published:
    the policy stamp (carrier read off the package), the attachment contract of the live
    version, inbound auth, the spec."""
    agent_id = _governed(monkeypatch, workspace, method)
    _deploy(agent_id, workspace, tmp_path, monkeypatch, s3)
    after_deploy = _row_says(agent_id)
    assert after_deploy["policy_applied"]["carrier"] is True
    assert after_deploy["attachments_are_the_live_versions"] is True

    agent = _reload_agent(agent_id)
    row = _mk_canary(
        agent_id=agent_id,
        artifacts={"agent_meta": {"id": agent_id, "resource_id": agent.resource_id},
                   "edited_spec": _spec_for(method, system_prompt="rejected"),
                   "setup": _setup_artifact(), "abtest": _abtest_artifact(), "rounds": []},
    )
    control = _control(v_current="4", v_candidate="5")
    monkeypatch.setattr(canary_svc, "control_client", lambda _ws=None: control)
    monkeypatch.setattr(canary_svc.canary_infra, "wait_default_serves", lambda *a, **kw: [])
    monkeypatch.setattr(canary_svc, "refuse_stale_base", lambda *a, **kw: None)
    minted: list[str] = []
    _real_mint(monkeypatch, tmp_path, minted)
    result = canary_svc.act_rollback(row.id, lambda _m: None)

    assert result["restored_version"] == "5" and len(minted) == 1
    assert _reload_agent(agent_id).version == "5"
    assert _row_says(agent_id) == after_deploy
    assert _reload_agent(agent_id).policy_applied["job_id"] == row.id


def test_after_a_promotion_the_row_says_what_the_candidates_package_carries(
    monkeypatch, engine, s3, workspace, tmp_path,
):
    agent_id = _governed(monkeypatch, workspace, "zip_runtime")
    edited = AgentSpec(**_spec_for("zip_runtime", system_prompt="promoted prompt"))
    stage_ctx = StageContext(agent_id=agent_id, deployment_id="", job_id="can45",
                             workspace=workspace, log=lambda _m: None)
    _mint(agent_id, edited, workspace, tmp_path, stage_ctx=stage_ctx)
    package = canary_svc._minted_package(stage_ctx)
    assert package == {"attachment_contract": "v1", "principal_carrier": True}
    setup = {**_setup_artifact(ramp_stage=2), "v_candidate": "4", "package": package,
             "deploy_policy": canary_svc._minted_narrowing(stage_ctx)}
    row = _mk_canary(
        agent_id=agent_id,
        artifacts={
            "agent_meta": {"id": agent_id}, "edited_spec": edited.model_dump(), "setup": setup,
            "abtest": _abtest_artifact(ramp_stage=2),
            "rounds": [_round(2, verdict={"verdict": "treatment-wins", "significant": True})],
        },
    )
    monkeypatch.setattr(canary_svc, "control_client", MagicMock)
    canary_svc.act_complete(row.id, lambda _m: None, allow_non_significant=False)

    says = _row_says(agent_id)
    assert says["policy_applied"]["carrier"] is True
    assert says["policy_applied"][policy_enforcement.CARRIER_READ] == "package"
    assert says["attachments_are_the_live_versions"] is True
    assert says["attachment_reason"] != "republish"
    assert says["spec"]["system_prompt"] == "promoted prompt"


@pytest.mark.parametrize("action", ["complete", "rollback"])
def test_a_version_minted_before_the_package_was_recorded_is_stamped_as_carrying_nothing(
    action, monkeypatch, engine, s3, workspace,
):
    """A canary whose setup recorded no package, decided now: its candidate (and a restore
    version an earlier attempt left) is read as a version a canary published without the
    carrier, whatever the mint decided. The row must not say otherwise — it reads as due a
    re-publish."""
    agent_id = _governed(monkeypatch, workspace, "zip_runtime")
    recorded_policy = {"active": True, "mode": "enforce", "declared": ["hr___get_employee"],
                    "carrier": True}
    artifacts = {
        "agent_meta": {"id": agent_id}, "edited_spec": _spec_for("zip_runtime"),
        "setup": {**_setup_artifact(ramp_stage=2), "v_candidate": "4",
                  "deploy_policy": recorded_policy},
        "abtest": _abtest_artifact(ramp_stage=2),
        "rounds": [_round(2, verdict={"verdict": "treatment-wins", "significant": True})],
    }
    control = MagicMock()
    control.get_agent_runtime.return_value = {"agentRuntimeVersion": "7", "status": "READY"}
    monkeypatch.setattr(canary_svc, "control_client", lambda _ws=None: control)
    monkeypatch.setattr(canary_svc, "refuse_stale_base", lambda *a, **kw: None)
    if action == "rollback":
        spec_sha = canary_svc._spec_digest(_reload_agent(agent_id).spec)
        artifacts["restore_pending"] = {
            "version": "7", "s3_key": "agents/x/canary/c-restore.zip", "spec_sha256": spec_sha,
            "deploy_policy": recorded_policy, "published_at": "2026-12-01T00:00:00+00:00"}
        monkeypatch.setattr(
            canary_svc.canary_infra, "wait_default_serves", lambda *a, **kw: [])
        row = _mk_canary(agent_id=agent_id, artifacts=artifacts)
        canary_svc.act_rollback(row.id, lambda _m: None)
    else:
        row = _mk_canary(agent_id=agent_id, artifacts=artifacts)
        canary_svc.act_complete(row.id, lambda _m: None, allow_non_significant=False)

    says = _row_says(agent_id)
    assert "carrier" not in says["policy_applied"] and says["carrier_flag"] is False
    assert says["attachments_are_the_live_versions"] is False
    with SessionLocal() as db:
        assert policy_enforcement.is_stale(db, db.get(Agent, agent_id)) is True


# ── the facts are read off the package ──────────────────────────────────────


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("carrier", [True, False])
def test_what_a_package_carries_is_read_off_its_files(method, carrier, workspace):
    spec = AgentSpec(**_spec_for(method))
    agent = Agent(workspace_id=workspace.id, name="hr-agent", method=method, spec={})
    package = version_build.package_renderer(method)(agent, spec, workspace, carrier)
    assert package.carrier is carrier
    assert package.facts == {"attachment_contract": "v1", "principal_carrier": carrier}


# ── startup: rows stamped for a version a canary published without the carrier ──


def _row(agent_id: str, *, applied: dict, publishes: list[tuple[str | None, str | None]],
         version: str, status: str = "active") -> str:
    """An agent whose version ledger holds ``publishes`` — ``(note, AWS version)`` in order —
    and whose row carries the ``policy_applied`` stamp ``applied``."""
    with SessionLocal() as db:
        agent = Agent(id=agent_id, workspace_id=WS, name=agent_id, method="zip_runtime",
                      status=status, version=version, resource_id=f"rt-{agent_id}",
                      spec=_spec_for("zip_runtime"),
                      policy_applied={"mode": "enforce", "applied_at": "2026-12-04T00:00:00+00:00",
                                      "job_id": "j", **applied})
        db.add(agent)
        db.flush()
        for note, aws_version in publishes:
            snapshots.record_snapshot(db, agent, note=note).aws_version = aws_version
        db.commit()
    return agent_id


def test_startup_marks_the_agents_whose_live_version_a_canary_published_without_the_carrier(
    monkeypatch, engine, s3, workspace,
):
    """Startup: an agent whose live version is one a canary published without the carrier
    (promoted or rolled back) says it carries the asker's identity and does not. Its row
    is put right — it then reads `policy_carrier: false` and `policy_stale`, the console's
    "re-publish" mark — and nobody else's row is touched."""
    _publish_hr_policies(workspace)
    _interceptor(monkeypatch, True)
    said_it_carried = {"carrier": True, "interceptor_decides": True}
    rolled = _row("rolled", applied=said_it_carried, version="3",
                  publishes=[(None, "1"), (snapshots.NOTE_CANARY_ROLLED_BACK, "3")])
    promoted = _row("promoted", applied=said_it_carried, version="2",
                    publishes=[(None, "1"), (snapshots.NOTE_CANARY_PROMOTED, "2")])
    # a re-publish after the canary that failed left a row without a version: the live
    # version is still the canary's
    failed_after = _row("failed-after", applied=said_it_carried, version="3",
                        publishes=[(None, "1"), (snapshots.NOTE_CANARY_ROLLED_BACK, "3"),
                                   (None, None)])
    untouched = [
        _row("redeployed", applied=said_it_carried, version="4",
             publishes=[(None, "1"), (snapshots.NOTE_CANARY_ROLLED_BACK, "3"), (None, "4")]),
        _row("never-canaried", applied=said_it_carried, version="2",
             publishes=[(None, "1"), (None, "2")]),
        _row("canary-of-1-0-8", applied={**said_it_carried, "carrier_read": "package"},
             version="3", publishes=[(None, "1"), (snapshots.NOTE_CANARY_ROLLED_BACK, "3")]),
        _row("no-carrier-anyway", applied={}, version="3",
             publishes=[(None, "1"), (snapshots.NOTE_CANARY_ROLLED_BACK, "3")]),
        _row("deleted", applied=said_it_carried, version="3", status="deleted",
             publishes=[(None, "1"), (snapshots.NOTE_CANARY_ROLLED_BACK, "3")]),
    ]
    before = {agent_id: dict(_reload_agent(agent_id).policy_applied) for agent_id in untouched}

    assert sorted(policy_enforcement.correct_canary_carrier_stamps()) == sorted(
        [rolled, promoted, failed_after])

    for agent_id in (rolled, promoted, failed_after):
        agent = _reload_agent(agent_id)
        assert agent.policy_applied == {
            "mode": "enforce", "applied_at": "2026-12-04T00:00:00+00:00", "job_id": "j",
            "carrier_read": "corrected"}
        assert policy_enforcement.carrier_flag(agent) is False
        with SessionLocal() as db:
            assert policy_enforcement.is_stale(db, db.get(Agent, agent_id)) is True
    assert {a: dict(_reload_agent(a).policy_applied) for a in untouched} == before
    with SessionLocal() as db:
        journal = db.query(PolicyChange).filter(PolicyChange.operator == "upgrade").all()
        assert sorted(c.requested["agent_id"] for c in journal) == sorted(
            [rolled, promoted, failed_after])
        assert {(c.operation, c.requested["reason"]) for c in journal} == {
            ("bundle.apply", "canary_version_without_carrier")}
        assert all(c.after == {"carrier": False, "interceptor_decides": False} for c in journal)
    # once: the second start finds nothing
    assert policy_enforcement.correct_canary_carrier_stamps() == []


def test_a_re_publish_of_a_marked_agent_clears_the_mark(
    monkeypatch, engine, s3, workspace, tmp_path,
):
    """The way back for such an agent is one ordinary re-publish: the new version carries
    the identity and the row says so."""
    agent_id = _governed(monkeypatch, workspace, "zip_runtime")
    with SessionLocal() as db:
        agent = db.get(Agent, agent_id)
        snapshots.record_snapshot(
            db, agent, note=snapshots.NOTE_CANARY_ROLLED_BACK).aws_version = str(agent.version)
        db.commit()
    assert policy_enforcement.correct_canary_carrier_stamps() == [agent_id]
    with SessionLocal() as db:
        assert policy_enforcement.is_stale(db, db.get(Agent, agent_id)) is True

    files, _ = _deploy(agent_id, workspace, tmp_path, monkeypatch, s3)

    assert any(INJECT_SNIPPET.encode() in content for content in files.values())
    agent = _reload_agent(agent_id)
    assert agent.policy_applied["carrier"] is True
    assert agent.policy_applied["carrier_read"] == "package"
    with SessionLocal() as db:
        assert policy_enforcement.is_stale(db, db.get(Agent, agent_id)) is False
