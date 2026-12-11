"""The interceptor on a gateway that fronts the COA target (contract amendment 18) — the
explicit attach step and what a policy engine's detach leaves in place.

Driven over the seams of the lifecycle graph test: the REAL attach hook and
``gateway_bootstrap.set_interceptor`` against a control plane with the service's replace
semantics (an update that drops a field is seen by the read-back), the CAS S3 the bundle
writer and the seal keys use, and the hub's ledger.
"""

# ruff: noqa: F811 — fixtures imported by name are test parameters below
from __future__ import annotations

import pytest

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.errors import AppError
from app.policy.interceptor import bundle as bundle_mod
from app.services import coa_gateway_identity, coa_seal, policy_engines, policy_gateway_state
from tests.graph.test_graph_policy_principal import (  # noqa: F401 — fixtures by name
    GW_A,
    LAMBDA,
    cas,
    compiler,
    engine,
    engines,
    gateway,
    kms,
    s3,
    seams,
)

WS = DEFAULT_WORKSPACE_ID


@pytest.fixture(autouse=True)
def _fresh_seal_cache():
    coa_seal.reset_cache()
    yield
    coa_seal.reset_cache()


def _attach(*, apply: bool, lines: list[str] | None = None) -> dict:
    with SessionLocal() as db:
        return coa_gateway_identity.attach(
            db, WS, GW_A, apply=apply, operator="test",
            log=(lines if lines is not None else []).append)


def _ledger_attached() -> bool:
    with SessionLocal() as db:
        return policy_gateway_state.gateway_interceptor_attached(db, GW_A)


def _seals() -> bool:
    """Whether the hub would seal a person's COA token for this workspace's gateway now."""
    from app.services.workspace import context_for_workspace

    return coa_seal.for_workspace(context_for_workspace(WS)) is not None


def _live_interceptors(control) -> list[str]:
    return [entry["interceptor"]["lambda"]["arn"]
            for entry in control.gateways[GW_A].get("interceptorConfigurations") or []]


def _seal_objects(store) -> list[str]:
    return sorted(key for key in store.objects
                  if key.startswith(bundle_mod.seal_keys_prefix(GW_A)))


RUNTIME_ARN = ("arn:aws-cn:bedrock-agentcore:cn-northwest-1:111122223333:"
               "runtime/coa_mcp_svc-AbCd123456")
RUNTIME_HOST = "bedrock-agentcore.cn-northwest-1.amazonaws.com.cn"


def _endpoint(arn: str = RUNTIME_ARN, host: str = RUNTIME_HOST) -> str:
    import urllib.parse

    quoted = urllib.parse.quote(arn, safe="")
    return f"https://{host}/runtimes/{quoted}/invocations?qualifier=DEFAULT"


def _coa_detail(**over) -> dict:
    """The data service's target as the wiring tool creates it."""
    return {"targetId": "t-coa", "name": "coa", "status": "READY",
            "targetConfiguration": {"mcp": {"mcpServer": {"endpoint": _endpoint()}}},
            "credentialProviderConfigurations": [{
                "credentialProviderType": "GATEWAY_IAM_ROLE",
                "credentialProvider": {"iamCredentialProvider": {"service": "bedrock-agentcore"}},
            }]} | over


def _with_coa_target(control, monkeypatch, detail: dict | None = None) -> None:
    monkeypatch.setattr(control, "list_gateway_targets", lambda **_kw: {"items": [
        {"name": "hr-database", "targetId": "t-hr"}, {"name": "coa", "targetId": "t-coa"}]},
        raising=False)
    monkeypatch.setattr(control, "get_gateway_target",
                        lambda **_kw: dict(detail if detail is not None else _coa_detail()),
                        raising=False)


# ─── the attach step ───────────────────────────────────────────────────────────


def test_a_dry_run_of_the_attach_step_changes_nothing(seams):
    control, store = seams["control"], seams["cas"]
    before = dict(store.objects)
    report = _attach(apply=False)
    assert report["apply"] is False and report["live_attached"] is False
    assert report["seal_keys"] == 0 and report["policy_engine"] is None
    assert control.updates == [] and store.objects == before
    assert not _ledger_attached() and not _seals()


def test_the_attach_step_readies_a_gateway_without_an_engine_and_then_attaches(
        seams, monkeypatch):
    """Seal key, engine key, grant and a LIVE bundle before the function is in the request
    path (without a bundle it denies every call); the ledger says attached only after the
    read-back — and from then on the hub seals for this gateway."""
    control, store = seams["control"], seams["cas"]
    order: list[str] = []
    monkeypatch.setattr(policy_engines, "_ensure_engine_key",
                        lambda facts: order.append("engine-key"))
    monkeypatch.setattr(policy_engines, "_grant_gateway_invoke",
                        lambda facts: order.append("grant"))
    update = control.update_gateway

    def recording_update(**payload):
        order.append("update-gateway")
        assert not _ledger_attached()  # not before the read-back
        return update(**payload)

    monkeypatch.setattr(control, "update_gateway", recording_update)
    lines: list[str] = []
    report = _attach(apply=True, lines=lines)
    assert order == ["engine-key", "grant", "update-gateway"]
    assert control.bundle_seen_at_update[GW_A] == [True], "attached before a bundle was live"
    assert _live_interceptors(control) == [LAMBDA]
    # the gateway's own bundle: no engine, the one seal key the function may open with
    version = store.pointer(GW_A)["version"]
    bundle = store.bundle(version, GW_A)
    assert bundle["attachment"] is None and report["bundle_version"] == version
    (key_object,) = _seal_objects(store)
    assert bundle["seal"]["keys"] == [key_object.rsplit("/", 1)[-1]]
    assert len(store.objects[key_object]) == 32
    bundle_mod.parse_bundle(bundle, expect_gateway_id=GW_A)  # what the Lambda reads
    assert _ledger_attached() and _seals()
    with SessionLocal() as db:
        assert coa_gateway_identity.status(db, GW_A) == {
            "target": "coa", "interceptor_attached": True, "path": "sealed",
            "sealed_for_data_service": False}
    # nothing of a key in what the step prints
    assert store.objects[key_object].hex() not in "\n".join(lines) + repr(report)
    # again: the same key, no second update of the gateway
    again = _attach(apply=True)
    assert again["live_attached"] is True and again["seal_keys"] == 1
    assert len(control.updates) == 1 and len(_seal_objects(store)) == 1
    assert _ledger_attached() and _seals()


def test_a_bundle_that_cannot_be_written_leaves_the_gateway_unattached(seams):
    control, store = seams["control"], seams["cas"]
    store.fail_prefix = bundle_mod.bundle_key(GW_A, 1)[:-len("1.json")]  # every version
    with pytest.raises(AppError) as error:
        _attach(apply=True)
    assert error.value.code == "policy.bundle_write_failed"
    assert control.updates == [] and _live_interceptors(control) == []
    assert not _ledger_attached() and not _seals()


def test_a_seal_key_that_cannot_be_created_leaves_the_gateway_unattached(seams):
    control, store = seams["control"], seams["cas"]
    store.fail_prefix = bundle_mod.seal_keys_prefix(GW_A)
    with pytest.raises(AppError) as error:
        _attach(apply=True)
    assert error.value.code == "gateway.coa_interceptor_not_ready"
    assert "AccessDenied" in error.value.message
    assert control.updates == [] and store.pointer(GW_A) is None
    assert not _ledger_attached() and not _seals()


def test_the_attach_step_refuses_while_the_platform_switch_is_off(seams, monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "policy_gateway_interceptor", False)
    with pytest.raises(AppError) as error:
        _attach(apply=True)
    assert error.value.code == "gateway.coa_interceptor_not_ready"
    assert seams["control"].updates == [] and _seal_objects(seams["cas"]) == []


def test_the_console_is_told_which_way_a_persons_token_travels(seams):
    with SessionLocal() as db:
        assert coa_gateway_identity.status(db, GW_A) == {
            "target": "coa", "interceptor_attached": False, "path": "none",
            "sealed_for_data_service": False}
    _attach(apply=True)
    with SessionLocal() as db:
        assert coa_gateway_identity.status(db, GW_A)["path"] == "sealed"


# ─── a policy engine comes and goes; the interceptor of a data gateway stays ───────────────


def _engine_attached(mode: str = "LOG_ONLY") -> str:
    with SessionLocal() as db:
        engine_id = policy_engines.create_engine(db, WS, name="hr", operator="test").id
        policy_engines.attach(db, WS, GW_A, engine_id=engine_id, mode=mode, operator="test")
        return engine_id


def _engine_detached() -> bool:
    with SessionLocal() as db:
        return policy_engines.detach(db, WS, GW_A, operator="test")


def test_detaching_an_engine_keeps_the_interceptor_on_a_gateway_with_the_coa_target(
        seams, monkeypatch):
    control, store = seams["control"], seams["cas"]
    _attach(apply=True)
    _engine_attached()
    assert store.bundle(store.pointer(GW_A)["version"], GW_A)["attachment"] is not None
    _with_coa_target(control, monkeypatch)
    updates = len(control.updates)
    assert _engine_detached() is True
    # the bundle says "no engine"; the function stays where it is and the hub goes on sealing
    bundle = store.bundle(store.pointer(GW_A)["version"], GW_A)
    assert bundle["attachment"] is None and len(bundle["seal"]["keys"]) == 1
    assert _live_interceptors(control) == [LAMBDA] and len(control.updates) == updates
    assert _ledger_attached() and _seals()
    with SessionLocal() as db:
        assert policy_engines.attachment_of(db, GW_A) is None
    # asked again there is nothing to detach — and the interceptor is still not taken off
    assert _engine_detached() is False
    assert _live_interceptors(control) == [LAMBDA] and _ledger_attached() and _seals()


def test_detaching_an_engine_takes_the_interceptor_off_a_gateway_without_the_coa_target(
        seams):
    control = seams["control"]  # its gateways have no targets
    _engine_attached()
    assert _live_interceptors(control) == [LAMBDA] and _ledger_attached()
    assert _engine_detached() is True
    assert _live_interceptors(control) == [] and not _ledger_attached() and not _seals()


def test_targets_that_cannot_be_listed_keep_the_interceptor(seams, monkeypatch):
    control = seams["control"]
    _engine_attached()

    def unlistable(**_kw):
        raise RuntimeError("AccessDenied")

    monkeypatch.setattr(control, "list_gateway_targets", unlistable)
    assert _engine_detached() is True
    assert _live_interceptors(control) == [LAMBDA] and _ledger_attached()


def test_a_gateway_without_a_configured_coa_target_never_keeps_it(seams, monkeypatch):
    from app.core.config import get_settings

    control = seams["control"]
    _engine_attached()
    _with_coa_target(control, monkeypatch)
    monkeypatch.setattr(get_settings(), "coa_gateway_target", "")
    assert _engine_detached() is True
    assert _live_interceptors(control) == [] and not _ledger_attached()


# ─── the command ───────────────────────────────────────────────────────────────


def _script():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "scripts" / "attach_policy_interceptor.py"
    spec = importlib.util.spec_from_file_location("attach_policy_interceptor", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_command_attaches_through_the_whole_step_and_says_what_it_did(
        seams, monkeypatch, capsys):
    import json

    from app.core.config import get_settings

    mod, control = _script(), seams["control"]
    monkeypatch.setattr(get_settings(), "resources",
                        {"policy_interceptor_function_arn": LAMBDA})
    # another function than the stage's: the bundle and the grant would not be for it
    assert mod._attach(GW_A, LAMBDA + "-other", apply=True) == 2
    assert control.updates == [] and not _ledger_attached()
    capsys.readouterr()
    assert mod._attach(GW_A, LAMBDA, apply=False) == 0
    assert json.loads(capsys.readouterr().out)["apply"] is False
    assert control.updates == [] and not _ledger_attached()
    assert mod._attach(GW_A, LAMBDA, apply=True) == 0
    out = capsys.readouterr()
    report = json.loads(out.out)
    assert report["gateway_id"] == GW_A and report["bundle_version"] >= 1
    assert "first seal key created" in out.err and "sealed for it from now on" in out.err
    assert _live_interceptors(control) == [LAMBDA] and _ledger_attached() and _seals()


def test_the_command_fails_loudly_and_attaches_nothing_when_a_part_cannot_be_done(
        seams, monkeypatch, capsys):
    from app.core.config import get_settings

    mod = _script()
    monkeypatch.setattr(get_settings(), "resources",
                        {"policy_interceptor_function_arn": LAMBDA})
    seams["cas"].fail_prefix = bundle_mod.seal_keys_prefix(GW_A)
    assert mod._attach(GW_A, LAMBDA, apply=True) == 1
    assert "FAILED: gateway.coa_interceptor_not_ready" in capsys.readouterr().err
    assert seams["control"].updates == [] and not _ledger_attached()


# ─── a new agent's role reaches the bundle with its deploy ─────────────────────


def _new_agent(name: str = "fresh-agent"):
    from app.models.ledger import Agent

    with SessionLocal() as db:
        row = Agent(workspace_id=WS, name=name, method="zip_runtime", status="deploying",
                    spec={"protocol": "http", "tools": []})
        db.add(row)
        db.commit()
        db.refresh(row)
        db.expunge(row)
        return row


def _role_of(agent) -> str:
    from app.services import agent_iam

    return agent_iam.role_name_for(agent.name, agent.id, None)


def _live_roles(store) -> set[str]:
    return set(store.bundle(store.pointer(GW_A)["version"], GW_A)["role_map"])


def test_a_finished_deploy_puts_the_agents_role_into_the_gateways_bundle(seams):
    """Not at the next reconcile (up to 300 s): until its role is in the bundle the
    interceptor does not know the caller, and puts no person's token on its COA calls."""
    from app.deployer import pipeline

    store = seams["cas"]
    _attach(apply=True)
    agent = _new_agent()
    assert _role_of(agent) not in _live_roles(store)
    version = store.pointer(GW_A)["version"]
    with SessionLocal() as db:
        deployment, job = pipeline.create_deployment(db, db.get(type(agent), agent.id))
        pipeline._finish(db, job.id, deployment.id, agent.id, None)
        assert db.get(type(agent), agent.id).status == "active"
    assert _role_of(agent) in _live_roles(store)
    assert store.pointer(GW_A)["version"] > version
    # a deploy that changes nothing the bundle says writes no new one
    version = store.pointer(GW_A)["version"]
    with SessionLocal() as db:
        deployment, job = pipeline.create_deployment(db, db.get(type(agent), agent.id),
                                                     mode="update")
        pipeline._finish(db, job.id, deployment.id, agent.id, None)
    assert store.pointer(GW_A)["version"] == version


def test_a_failed_deploy_and_a_gateway_nothing_reads_a_bundle_on_write_none(seams):
    from app.deployer import pipeline
    from app.services import policy_gateway_publish

    store = seams["cas"]
    agent = _new_agent()
    with SessionLocal() as db:
        # never attached, nothing live: nothing to write for
        assert policy_gateway_publish.publish_after_deploy(db, WS) is False
    assert store.pointer(GW_A) is None
    _attach(apply=True)
    version = store.pointer(GW_A)["version"]
    later = _new_agent("later-agent")
    with SessionLocal() as db:
        deployment, job = pipeline.create_deployment(db, db.get(type(later), later.id))
        pipeline._finish(db, job.id, deployment.id, later.id, "boom")
    assert store.pointer(GW_A)["version"] == version
    assert agent.id != later.id


def test_a_bundle_that_cannot_be_written_does_not_fail_the_deploy(seams):
    from app.deployer import pipeline

    store = seams["cas"]
    _attach(apply=True)
    agent = _new_agent()
    store.fail_prefix = bundle_mod.bundle_key(GW_A, 1)[:-len("1.json")]
    with SessionLocal() as db:
        deployment, job = pipeline.create_deployment(db, db.get(type(agent), agent.id))
        pipeline._finish(db, job.id, deployment.id, agent.id, None)
        assert db.get(type(agent), agent.id).status == "active"
        assert db.get(type(job), job.id).status == "succeeded"
    assert _role_of(agent) not in _live_roles(store)  # the reconciler's to write


# ─── an operator's rotation of the seal key ─────────────────────────────────────


def _rotate_script():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "scripts" / "rotate_coa_seal_key.py"
    spec = importlib.util.spec_from_file_location("rotate_coa_seal_key", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_a_rotation_names_the_new_key_in_the_bundle_before_the_hub_seals_with_it(
        seams, capsys):
    import json
    import time

    from app.services.workspace import context_for_workspace

    mod, store = _rotate_script(), seams["cas"]
    assert mod.main(["--apply"]) == 2  # no key yet: the attach step makes the first one
    assert "no seal key" in capsys.readouterr().err and _seal_objects(store) == []
    _attach(apply=True)
    (first,) = _seal_objects(store)
    # the first key is younger than its activation window: a rotation is under way
    assert mod.main(["--apply"]) == 2 and _seal_objects(store) == [first]
    later = time.time() + coa_seal.ACTIVATE_AFTER_S + 5
    capsys.readouterr()
    assert mod.main([], now=later) == 0  # dry run
    assert json.loads(capsys.readouterr().out)["apply"] is False
    assert _seal_objects(store) == [first]
    version = store.pointer(GW_A)["version"]
    assert mod.main(["--apply"], now=later) == 0
    out = capsys.readouterr().out
    report = json.loads(out)
    objects = _seal_objects(store)
    assert len(objects) == 2 and first in objects
    kids = [name.rsplit("/", 1)[-1] for name in objects]
    assert report["created"] in kids and report["created"] != first.rsplit("/", 1)[-1]
    # every interceptor is told of the new key now …
    assert store.pointer(GW_A)["version"] == report["bundle_version"] > version
    assert sorted(store.bundle(report["bundle_version"], GW_A)["seal"]["keys"]) == sorted(kids)
    # … and the hub goes on sealing with the old one until the new one is 180 s old
    ctx = context_for_workspace(WS)
    keys = coa_seal.list_keys(ctx, "launchpad-artifacts-test", GW_A, fresh=True)
    assert coa_seal.sealing_key(keys, later + 1).kid == first.rsplit("/", 1)[-1]
    assert coa_seal.sealing_key(keys, later + coa_seal.ACTIVATE_AFTER_S).kid == report["created"]
    # key ids and ages only
    for name in objects:
        assert store.objects[name].hex() not in out and repr(store.objects[name]) not in out


def test_a_rotation_whose_bundle_cannot_be_written_takes_the_new_key_back(seams, capsys):
    import time

    mod, store = _rotate_script(), seams["cas"]
    _attach(apply=True)
    (first,) = _seal_objects(store)
    version = store.pointer(GW_A)["version"]
    store.fail_prefix = bundle_mod.bundle_key(GW_A, 1)[:-len("1.json")]
    later = time.time() + coa_seal.ACTIVATE_AFTER_S + 5
    assert mod.main(["--apply"], now=later) == 1
    assert "deleted again" in capsys.readouterr().err
    assert _seal_objects(store) == [first] and store.pointer(GW_A)["version"] == version


def test_a_scheduled_rotation_whose_bundle_cannot_be_written_leaves_no_unnamed_key(
        seams, monkeypatch):
    """The weekly rotation runs where the bundle is written. A key the bundle does not name
    would come into use after 180 s and nothing could open what the hub sealed with it."""
    from app.services import policy_gateway_publish

    store = seams["cas"]
    _attach(apply=True)
    (first,) = _seal_objects(store)
    version = store.pointer(GW_A)["version"]
    monkeypatch.setattr(coa_seal, "ROTATE_EVERY_S", 0)  # a rotation is due at every write
    store.fail_prefix = bundle_mod.bundle_key(GW_A, 1)[:-len("1.json")]
    with SessionLocal() as db:
        assert policy_gateway_publish.publish_gateway(
            db, GW_A, trigger="reconcile", operator=None, workspace_id=WS) is None
    assert _seal_objects(store) == [first] and store.pointer(GW_A)["version"] == version
    # written: the new key and the bundle that names it arrive together
    store.fail_prefix = None
    with SessionLocal() as db:
        written = policy_gateway_publish.publish_gateway(
            db, GW_A, trigger="reconcile", operator=None, workspace_id=WS)
    kids = sorted(name.rsplit("/", 1)[-1] for name in _seal_objects(store))
    assert len(kids) == 2
    assert sorted(store.bundle(written["version"], GW_A)["seal"]["keys"]) == kids


# ─── what the console is told ──────────────────────────────────────────────────


def _data_identity() -> dict:
    with SessionLocal() as db:
        return policy_engines.attachment_view(db, GW_A, workspace_id=WS)["data_identity"]


def test_the_gateway_view_says_when_the_interceptor_is_still_to_be_attached(
        seams, monkeypatch):
    control = seams["control"]
    # no COA target on the gateway: nothing to attach an interceptor for
    assert _data_identity() == {"target": "coa", "interceptor_attached": False,
                                "path": "none", "has_target": False,
                                "sealed_for_data_service": False,
                                "target_problem": None, "needs_attach": False}
    _with_coa_target(control, monkeypatch)
    # … and from here on the view also says whether AgentCore records the gateway's requests
    unrecorded = {"application_logs": {"state": "off", "resources": [],
                                       "destination_types": []}}
    assert _data_identity() == {"target": "coa", "interceptor_attached": False,
                                "path": "none", "has_target": True,
                                "sealed_for_data_service": False,
                                "target_problem": None, "needs_attach": True} | unrecorded
    _attach(apply=True)
    assert _data_identity() == {"target": "coa", "interceptor_attached": True,
                                "path": "sealed", "has_target": True,
                                "sealed_for_data_service": False,
                                "target_problem": None, "needs_attach": False} | unrecorded
    # the view inside a list makes no call for it
    with SessionLocal() as db:
        assert "data_identity" not in policy_engines.attachment_view(db, GW_A)


def test_targets_that_cannot_be_listed_are_unknown_to_the_view_not_an_error(
        seams, monkeypatch):
    def unlistable(**_kw):
        raise RuntimeError("AccessDenied")

    monkeypatch.setattr(seams["control"], "list_gateway_targets", unlistable)
    view = _data_identity()
    assert view["has_target"] is None and view["needs_attach"] is False


# ─── what is behind the data target's name ─────────────────────

OTHER_ACCOUNT = RUNTIME_ARN.replace("111122223333", "999900001111")
OTHER_REGION = RUNTIME_ARN.replace("cn-northwest-1", "cn-north-1")
NOT_THE_DATA_SERVICE = [
    ("somebody's server", _coa_detail(targetConfiguration={"mcp": {"mcpServer": {
        "endpoint": "https://somebody.example.test/mcp"}}}),
     "endpoint_is_not_a_runtime_of_this_account"),
    ("a runtime of another account", _coa_detail(targetConfiguration={"mcp": {"mcpServer": {
        "endpoint": _endpoint(OTHER_ACCOUNT)}}}), "endpoint_is_not_a_runtime_of_this_account"),
    ("a runtime of another region", _coa_detail(targetConfiguration={"mcp": {"mcpServer": {
        "endpoint": _endpoint(OTHER_REGION)}}}), "endpoint_is_not_a_runtime_of_this_account"),
    ("the runtime's host spelled by somebody", _coa_detail(targetConfiguration={"mcp": {
        "mcpServer": {"endpoint": _endpoint(
            host="bedrock-agentcore.cn-northwest-1.amazonaws.com.cn.example.test")}}}),
     "endpoint_is_not_a_runtime_of_this_account"),
    ("plain http", _coa_detail(targetConfiguration={"mcp": {"mcpServer": {
        "endpoint": _endpoint().replace("https://", "http://")}}}),
     "endpoint_is_not_a_runtime_of_this_account"),
    ("an OpenAPI target", _coa_detail(targetConfiguration={"mcp": {"openApiSchema": {}}}),
     "not_an_mcp_server_target"),
    ("called with a stored credential", _coa_detail(credentialProviderConfigurations=[{
        "credentialProviderType": "OAUTH", "credentialProvider": {}}]),
     "not_called_as_the_gateway_role"),
    ("called with no credential", _coa_detail(credentialProviderConfigurations=[]),
     "not_called_as_the_gateway_role"),
]


@pytest.mark.parametrize(("detail", "problem"), [row[1:] for row in NOT_THE_DATA_SERVICE],
                         ids=[row[0] for row in NOT_THE_DATA_SERVICE])
def test_a_target_that_only_carries_the_data_services_name_is_not_the_data_target(
        seams, monkeypatch, caplog, detail, problem):
    """The hub goes by the NAME; what is behind it is checked wherever it looks. A target of
    that name which is not an MCP-server target called as the gateway's role at a runtime of
    this account and region is not treated as the data target — and an administrator is
    told."""
    control = seams["control"]
    _with_coa_target(control, monkeypatch, detail)
    view = _data_identity()
    assert (view["has_target"], view["target_problem"], view["needs_attach"]) == (
        False, problem, False)
    # … so an engine's detach does not keep the interceptor for it
    _engine_attached()
    with caplog.at_level("WARNING", logger="launchpad.policy"):
        assert _engine_detached() is True
    assert _live_interceptors(control) == [] and not _ledger_attached()
    assert problem in caplog.text and "not this environment's data service" in caplog.text


def test_the_data_services_own_target_is_recognised_and_an_exact_runtime_is_compared_when_known(
        seams, monkeypatch):
    from app.services.workspace import context_for_workspace

    ctx = context_for_workspace(WS)
    assert coa_gateway_identity.runtime_arn_of(_endpoint(), ctx) == RUNTIME_ARN
    assert coa_gateway_identity.target_problem(_coa_detail(), ctx) is None
    assert coa_gateway_identity.target_problem(_coa_detail(), ctx, runtime_arn=RUNTIME_ARN) is None
    # the deployment tool knows which runtime it is: another runtime of this account is not it
    assert coa_gateway_identity.target_problem(
        _coa_detail(), ctx, runtime_arn=RUNTIME_ARN + "x") == (
            "endpoint_is_not_the_data_services_runtime")
    for bad in (None, 7, "", "https://bedrock-agentcore.cn-northwest-1.amazonaws.com.cn/",
                _endpoint("arn:aws-cn:bedrock-agentcore:cn-northwest-1:111122223333:runtime/")):
        assert coa_gateway_identity.runtime_arn_of(bad, ctx) is None



# ─── "attached" is not "whole": the read-only verification ─────


class _Function:
    """``GetFunctionConfiguration`` of the interceptor as the bootstrap stage of THIS release
    leaves it; a test changes what a broken environment would show."""

    def __init__(self) -> None:
        from app.policy.interceptor.core import COA_TARGET_ENV
        from app.services import policy_interceptor

        self.variables = {
            "LAUNCHPAD_POLICY_BUCKET": "launchpad-artifacts-test",
            "LAUNCHPAD_POLICY_GATEWAY_ID": GW_A,
            COA_TARGET_ENV: "coa",
            policy_interceptor.DIGEST_ENV: policy_interceptor.source_digest(
                policy_interceptor.requirements()),
        }
        self.status = "Successful"
        self.asked: list[str] = []

    def get_function_configuration(self, *, FunctionName):  # noqa: N803
        self.asked.append(FunctionName)
        return {"FunctionName": FunctionName, "LastUpdateStatus": self.status,
                "Environment": {"Variables": dict(self.variables)}}


@pytest.fixture
def whole(seams, monkeypatch):
    """A gateway whose sealed path is whole: attached by the step, the function of this
    release, the data service's target on it."""
    from app.services import aws_clients

    function = _Function()
    store = seams["cas"]
    monkeypatch.setattr(aws_clients, "client",
                        lambda service, ctx, **kw: function if service == "lambda" else store)
    _attach(apply=True)
    _with_coa_target(seams["control"], monkeypatch)
    return {"function": function, "store": store, "control": seams["control"]}


def _verify(runtime_arn: str = "") -> dict:
    with SessionLocal() as db:
        return coa_gateway_identity.verify(db, WS, GW_A, runtime_arn=runtime_arn)


def test_a_whole_sealed_path_verifies_and_the_verification_changes_nothing(whole):
    before = dict(whole["store"].objects)
    report = _verify(RUNTIME_ARN)
    assert report["ok"] is True and report["problems"] == []
    assert report["live_attached"] is True and report["ledger_attached"] is True
    assert report["function"]["digest"] == report["function"]["digest_wanted"]
    assert report["seal"]["sealing_key"] in report["seal"]["published"]
    assert report["data_target"] == {"name": "coa", "present": True, "problem": None}
    assert whole["function"].asked == [LAMBDA]
    assert whole["store"].objects == before and len(whole["control"].updates) == 1
    # nothing of a key in the answer
    for name in _seal_objects(whole["store"]):
        assert whole["store"].objects[name].hex() not in repr(report)


def _problems(runtime_arn: str = "") -> str:
    report = _verify(runtime_arn)
    assert report["ok"] is False and report["problems"]
    return " | ".join(report["problems"])


def test_a_function_whose_code_is_not_this_checkouts_is_found(whole):
    """The gateway reads "attached" and the function would open no sealed token."""
    from app.services import policy_interceptor

    whole["function"].variables[policy_interceptor.DIGEST_ENV] = "0" * 64
    assert "does not run this release's code" in _problems()
    del whole["function"].variables[policy_interceptor.DIGEST_ENV]
    assert "does not run this release's code" in _problems()


@pytest.mark.parametrize("configured", [None, "", "warehouse"])
def test_a_function_not_configured_for_the_data_target_is_found(whole, configured):
    """Without the target's name the function puts no person's token on any call."""
    from app.policy.interceptor.core import COA_TARGET_ENV

    if configured is None:
        del whole["function"].variables[COA_TARGET_ENV]
    else:
        whole["function"].variables[COA_TARGET_ENV] = configured
    assert "is configured for the data target" in _problems()


def test_a_live_bundle_that_does_not_name_the_hubs_key_is_found(whole):
    """The hub would have nothing to seal with — every data call refused, gateway "attached"."""
    import json

    store = whole["store"]
    version = store.pointer(GW_A)["version"]
    bundle = store.bundle(version, GW_A)
    bundle["seal"] = {"keys": []}
    store.objects[bundle_mod.bundle_key(GW_A, version)] = json.dumps(bundle).encode()
    found = _problems()
    assert "cannot seal a person's token" in found and "seal_key_unpublished" in found
    # … and so is a gateway whose key is gone, or whose bundle cannot be read
    for name in _seal_objects(store):
        del store.objects[name]
    assert "seal_key_missing" in _problems()


def test_a_gateway_that_is_not_attached_or_not_recorded_is_found(whole, monkeypatch):
    with SessionLocal() as db:
        policy_gateway_state.record_detach(db, GW_A)
        db.commit()
    assert "ledger does not say" in _problems()
    whole["control"].gateways[GW_A]["interceptorConfigurations"] = []
    assert "does not carry this environment's interceptor" in _problems()


def test_a_target_that_only_carries_the_data_services_name_is_found(whole, monkeypatch):
    _with_coa_target(whole["control"], monkeypatch, _coa_detail(targetConfiguration={
        "mcp": {"mcpServer": {"endpoint": "https://somebody.example.test/mcp"}}}))
    found = _problems()
    assert "not this environment's data service" in found
    assert "endpoint_is_not_a_runtime_of_this_account" in found


def test_the_deployment_tools_runtime_is_compared_exactly(whole):
    """Another runtime of this account passes the hub's own look; the tool that knows which
    runtime the data service is does not let it."""
    assert _verify()["ok"] is True
    assert "endpoint_is_not_the_data_services_runtime" in _problems(RUNTIME_ARN + "x")


def test_a_function_that_cannot_be_read_or_whose_update_failed_is_found(whole, monkeypatch):
    whole["function"].status = "Failed"
    assert "last update is 'Failed'" in _problems()

    def refused(**_kw):
        raise RuntimeError("AccessDenied")

    monkeypatch.setattr(whole["function"], "get_function_configuration", refused)
    assert "function cannot be read" in _problems()


def test_the_command_verifies_and_exits_1_on_a_finding(whole, capsys):
    import json

    from app.services import policy_interceptor

    mod = _script()
    assert mod._verify(GW_A, RUNTIME_ARN) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    whole["function"].variables[policy_interceptor.DIGEST_ENV] = "0" * 64
    assert mod._verify(GW_A, RUNTIME_ARN) == 1
    out = capsys.readouterr()
    assert json.loads(out.out)["ok"] is False
    assert "NOT WHOLE: the interceptor function does not run this release's code" in out.err


@pytest.mark.parametrize("runtime_arn", ["", RUNTIME_ARN], ids=["by-hand", "deployment-tool"])
def test_a_gateway_without_the_data_target_is_not_a_whole_sealed_path(
        whole, monkeypatch, runtime_arn):
    """The target was deleted, or wired under another name than the hub's setting: the hub
    treats no tool as a data tool and seals for nothing."""
    monkeypatch.setattr(whole["control"], "list_gateway_targets", lambda **_kw: {"items": [
        {"name": "hr-database", "targetId": "t-hr"}]}, raising=False)
    report = _verify(runtime_arn)
    assert report["ok"] is False and report["data_target"] == {
        "name": "coa", "present": False, "problem": None}
    (problem,) = report["problems"]
    assert "has no target named 'coa'" in problem and "create-target" in problem


def test_a_host_without_a_configured_data_target_is_not_a_whole_sealed_path(
        whole, monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "coa_gateway_target", "")
    found = _problems()
    assert "no data target is configured on this host" in found
    assert "is configured for the data target" in found  # … and the function has one


def test_the_command_refuses_an_empty_runtime(capsys):
    """An empty value would silently mean "do not compare the exact runtime"."""
    assert _script().main(["--verify", "--coa-runtime-arn", ""]) == 2
    assert "--coa-runtime-arn is empty" in capsys.readouterr().err

