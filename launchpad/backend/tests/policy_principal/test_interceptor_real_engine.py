"""The interceptor against the REAL engine (``launchpad-policy-engine``): the interceptor
Lambda code, over its own stdlib HTTP transport and the vendored codec, drives the Rust
service end to end — HMAC, the amendment-1 entities, the amendment-3 set handshake.

Runs against this worktree's release binary (``policy-engine/target/release/…``, built by the
gate's policy-engine step before the backend pytest step) and the crate's assets; skipped,
never failed, while the binary is absent. ``LP_ENGINE_BIN`` / ``LP_ENGINE_ASSETS`` override
(``tests/policy_principal/conftest.py``):

    cd policy-engine && cargo build --locked --release
    cd backend && uv run pytest tests/policy_principal/test_interceptor_real_engine.py -q

The set is installed under the /3 fixture's ``attachment.engine_id`` — the Global model keys
one Dogwood set per ENGINE, and the Lambda asks the engine for ``ws = engine_id``
(``core.py``); a set installed under a workspace key answers every call with
``temporal_set_mismatch``.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import socket
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.policy import contracts
from app.policy.contracts import codec
from app.policy.interceptor import bundle as bundle_mod
from app.policy.interceptor import core, handler
from app.policy.interceptor.bundle import BundleSource, bundle_key, pointer_key
from app.policy.interceptor.engine_client import EngineClient, http_transport
from tests.policy_principal.conftest import (
    ENGINE_ASSETS,
    ENGINE_BIN,
    load_fixture,
    needs_real_engine,
)
from tests.policy_principal.engine_harness import short_socket_dir
from tests.policy_principal.fakes import EphemeralSigner

pytestmark = needs_real_engine

GW = "launchpad-gw-exampleid0"
BUCKET = "bkt"
ROLE_ARN = "arn:aws-cn:iam::123456789012:role/launchpad-agent-hr-helpdesk-ab12cd34"
POLICIES = [
    {"id": "pol_agent", "version": 1, "mode": "active", "stage": "a", "kind": "stateless",
     "text": 'permit (principal in AgentCore::Agent::"ag_hrhelp01", '
             'action in AgentCore::Action::"CallTool", resource);'},
    {"id": "pol_payoutadm", "version": 2, "mode": "active", "stage": "bt", "kind": "stateless",
     "text": 'forbid (principal, action == AgentCore::Action::"hr-database___create_payout", '
             'resource) unless { principal in AgentCore::Role::"admin" };'},
    {"id": "pol_users", "version": 1, "mode": "active", "stage": "bt", "kind": "stateless",
     "text": 'permit (principal, action in AgentCore::Action::"CallTool", resource);'},
]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextlib.contextmanager
def _serve(tmp_path, policies, schema, binary=ENGINE_BIN):
    """A running engine shard (of ``binary``) holding ``policies`` under ``schema``."""
    key = secrets.token_bytes(contracts.ENGINE_KEY_BYTES)
    (tmp_path / "key").write_bytes(key)
    # a Unix socket path is 107 bytes at most: not under tmp_path, whose length follows TMPDIR
    port, control = _free_port(), short_socket_dir() / "control.sock"
    proc = subprocess.Popen(
        [str(binary), "--shard", "0", "--shards", "1",
         "--state-dir", str(tmp_path / "state"),
         "--listen", f"127.0.0.1:{port}", "--control", str(control),
         "--key-file", str(tmp_path / "key"), "--audit", str(tmp_path / "audit.jsonl"),
         "--workers", "2"],
        stderr=subprocess.PIPE)
    deadline = time.time() + 15
    while time.time() < deadline and not control.exists():
        time.sleep(0.05)
    # the set key is the ENGINE id the bundle's attachment names — what the Lambda sends as
    # ``ws`` on every decide (amendment 11: one set per engine, not per workspace)
    engine_id = load_fixture("gateway_bundle.json")["attachment"]["engine_id"]
    with socket.socket(socket.AF_UNIX) as s:
        s.connect(str(control))
        s.sendall((json.dumps({
            "op": "install", "ws": engine_id, "policy_set_version": "ps-1",
            "temporal_set_version": 0, "policies": policies, "schema": schema,
            "event_schema": ""}) + "\n").encode())
        data = b""
        while not data.endswith(b"\n"):
            data += s.recv(65536)
    assert json.loads(data) == {"ok": True, "errors": []}, data
    try:
        yield SimpleNamespace(port=port, key=key, engine_id=engine_id,
                              audit=tmp_path / "audit.jsonl")
    finally:
        proc.terminate()
        proc.wait(timeout=10)


@pytest.fixture
def engine(tmp_path):
    schema = (ENGINE_ASSETS / "demo.cedarschema").read_text(encoding="utf-8")
    with _serve(tmp_path, POLICIES, schema) as served:
        yield served


def _deps(engine, signer, *, policy_set_version="ps-1", governed=None, temporal=()):
    """``temporal``: the tools a temporal policy of the installed set refers to (recorded)."""
    raw = load_fixture("gateway_bundle.json")
    if governed is not None:
        raw["attachment"]["governed_actions"] = [core.action_entity(t) for t in governed]
    raw["pubkeys"] = {signer.kid: signer.public_spki_b64}
    raw["engine"]["endpoints"] = [f"127.0.0.1:{engine.port}"]
    raw["engine"]["shards"] = 1
    attachment = raw["attachment"]
    assert attachment["engine_id"] == engine.engine_id  # the installed set IS this bundle's
    attachment.update(policy_set_version=policy_set_version, temporal_set_version=0,
                      temporal_count=1 if temporal else 0,
                      temporal_referenced_actions=[core.action_entity(t) for t in temporal])
    objects = {
        bundle_key(GW, raw["version"]): json.dumps(raw).encode(),
        pointer_key(GW): json.dumps(bundle_mod.pointer(GW, raw["version"], "t")).encode(),
        raw["engine"]["key_s3_key"]: engine.key,
    }
    source = BundleSource(bucket=BUCKET, gateway_id=GW, fetch=lambda _b, k: objects[k])
    lines: list[dict] = []
    deps = core.Deps(
        source=source, audit=lines.append,
        engine=lambda b, k: EngineClient(endpoints=b.endpoints, shards=b.shards, key=k,
                                         transport=http_transport),
        clock=time.time)
    deps.lines = lines  # the decision lines the handler emitted, in order
    return deps, raw


def _event(token: str, tool: str = "hr-database___create_payout", arguments=None):
    event = load_fixture("interceptor_events/request_tools_call_role.json")["event"]
    params = event["mcp"]["gatewayRequest"]["body"]["params"]
    params["name"] = tool
    params["arguments"] = ({"employee_id": "EMP-1024", "amount": 420} if arguments is None
                           else arguments)
    params["_meta"]["launchpad/principal"] = token
    event["mcp"]["gatewayRequest"]["context"]["identity"]["awsPrincipalArn"] = ROLE_ARN
    return event


def _token(signer, username: str, role: str) -> str:
    now = int(time.time())
    claims = dict(load_fixture("claims_valid.json")["cases"][0]["claims"])
    claims.update(iat=now - 10, exp=now + 600, jti=f"jti-{username}-{now}",
                  p={"kind": "user", "id": username, "label": username, "role": role})
    return signer.token(claims)


def _run(deps, raw, event):
    context = SimpleNamespace(aws_request_id="r", client_context=SimpleNamespace(
        custom={"GATEWAY_ARN": raw["gateway_arn"], "REQUEST_ID": "gw-1"}))
    return handler.handle(event, context, deps)


def test_member_payout_is_denied_by_the_policy_and_an_admin_passes(engine):
    signer = EphemeralSigner()
    deps, raw = _deps(engine, signer)
    out = _run(deps, raw, _event(_token(signer, "hr-intern", "member")))
    error = out["mcp"]["transformedGatewayResponse"]["body"]["error"]
    assert error["message"] == contracts.deny_message(
        "Policy evaluation denied due to pol_payoutadm"), error
    assert error["data"]["stage"] == "bt"
    # the decision line names the engine whose set decided (the Global-model row keys)
    (line,) = deps.lines
    row = line["launchpad.policy.decision"]
    assert row["decision"] == "deny" and row["stage_bt"] == "deny", row
    assert row["engine_id"] == engine.engine_id and row["gateway_id"] == GW, row
    assert row["policy_ids"] == ["pol_payoutadm"], row
    out = _run(deps, raw, _event(_token(signer, "demo-admin", "admin")))
    assert "transformedGatewayRequest" in out["mcp"], out
    out = _run(deps, raw, _event(_token(signer, "hr-intern", "member"),
                                 tool="hr-database___get_employee"))
    assert "transformedGatewayRequest" in out["mcp"], out
    assert [ln["launchpad.policy.decision"]["decision"] for ln in deps.lines] == [
        "deny", "allow", "allow"], deps.lines


def test_a_bundle_on_another_set_version_is_refused_by_the_handshake(engine):
    signer = EphemeralSigner()
    deps, raw = _deps(engine, signer, policy_set_version="ps-0")
    out = _run(deps, raw, _event(_token(signer, "demo-admin", "admin")))
    error = out["mcp"]["transformedGatewayResponse"]["body"]["error"]
    assert error["data"]["reason_code"] == "temporal_set_mismatch", error


def test_a_wrong_hmac_key_is_unauthorized(engine):
    signer = EphemeralSigner()
    deps, raw = _deps(engine, signer)
    deps.engine = lambda b, _k: EngineClient(endpoints=b.endpoints, shards=b.shards,
                                             key=b"x" * 32, transport=http_transport)
    out = _run(deps, raw, _event(_token(signer, "demo-admin", "admin")))
    error = out["mcp"]["transformedGatewayResponse"]["body"]["error"]
    assert error["data"]["reason_code"] == "engine_unauthorized", error


# ── a replay, decided as the person who started it (amendment 16) ──────────


def _replay_token(monkeypatch, signer, initiator, job_id: str, *, channel: str = "eval",
                  data_bucket=None) -> str:
    """The token the HUB issues for a replay job of ``initiator`` — the product path
    (``eval_tokens.prepare``), signed by the key the bundle trusts.

    ``data_bucket`` (the artifacts bucket to use): the tested agent reaches the COA target
    (the fixture's ``hr-database``) and the gateway's interceptor is, by the ledger,
    attached and has a seal key in that bucket — so the hub seals the initiator's COA
    token into the job's principal token (contract amendment 18)."""
    from app.core.config import get_settings
    from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
    from app.evaluation import jobs
    from app.models.ledger import Agent
    from app.models.policy import PolicyEngine, PolicyEngineAttachment
    from app.services import aws_clients, eval_tokens, principal_mint, principal_token
    from tests.conftest import set_default_resources, ws_ctx
    from tests.policy_principal.test_eval_tokens import _S3
    from tests.policy_principal.test_eval_tokens import BUCKET as ARTIFACTS
    from tests.policy_principal.test_principal_token import StubKms

    engine_id = load_fixture("gateway_bundle.json")["attachment"]["engine_id"]
    set_default_resources({"gateway_id": GW, "artifacts_bucket": ARTIFACTS})
    with SessionLocal() as db:
        if db.get(Agent, "ag_hrhelp01") is None:
            db.add(Agent(id="ag_hrhelp01", workspace_id=DEFAULT_WORKSPACE_ID, name="hr-helpdesk",
                         method="zip_runtime", status="active", arn="arn:rt-hr",
                         resource_id="rt-hr", spec={"protocol": "http", "tools": []}))
            db.add(PolicyEngine(id=engine_id, workspace_id=DEFAULT_WORKSPACE_ID, name="hr",
                                temporal_set_version=0))
            db.add(PolicyEngineAttachment(gateway_id=GW, engine_id=engine_id, mode="ENFORCE"))
            db.commit()
        agent = db.get(Agent, "ag_hrhelp01")
        db.expunge(agent)
    stub = StubKms(signer)
    stub.describe_key = lambda **kw: {"KeyMetadata": {
        "KeyId": signer.kid, "KeySpec": "ECC_NIST_P256", "KeyUsage": "SIGN_VERIFY",
        "Enabled": True}}
    principal_mint.reset_signer()
    monkeypatch.setattr(principal_token, "hub_signer",
                        lambda: principal_token.KmsSigner(stub, "alias/launchpad-principal"))
    monkeypatch.setattr(get_settings(), "policy_gateway_interceptor", True)
    bucket = data_bucket if data_bucket is not None else _S3()
    monkeypatch.setattr(aws_clients, "client", lambda service, ctx, **kw: bucket)
    job = jobs.JobSpec(job_id=job_id, job_type="batch_eval", attempt=1, workspace={}, sink={},
                       spec={"target": {"runtime_arn": "arn:rt-hr", "agent_id": "ag_hrhelp01"},
                             "replay": True,
                             "sessions": [{"session_id": "s" * 40, "prompts": ["pay out"]}]})
    ws = ws_ctx({"artifacts_bucket": ARTIFACTS, "gateway_id": GW}, id=DEFAULT_WORKSPACE_ID)
    if data_bucket is not None:
        from app.services import coa_seal, policy_gateway_state

        ws = ws_ctx({"artifacts_bucket": ARTIFACTS, "gateway_id": GW,
                     "gateway_url": "https://gw.example/mcp"}, id=DEFAULT_WORKSPACE_ID)
        agent.spec = {"protocol": "http", "tools": [{"type": "gateway", "name": "hr-database"}]}
        with SessionLocal() as db:
            policy_gateway_state.record_attach(db, GW, "arn:aws-cn:lambda:::function:x")
            db.commit()
        coa_seal.reset_cache()
        coa_seal.ensure(ws, ARTIFACTS, GW)
        # … and a live bundle names that key: the hub seals with no other
        from tests.policy_fakes import publish_seal_keys

        publish_seal_keys(ws, ARTIFACTS, GW)
    assert eval_tokens.prepare(ws, agent, job, initiator=initiator, channel=channel,
                               owner_kind="eval_run", owner_id=job_id)["principal"] is True
    return json.loads(bucket.objects[eval_tokens.tokens_key(job_id)])["token"]


def test_a_replays_sealed_token_is_opened_by_the_interceptor_and_decided_by_the_engine(
        engine, monkeypatch):
    """Amendment 18 end to end for a replay, nothing sealed by hand: the hub
    (``eval_tokens.prepare``) seals the initiator's COA token into the job's principal
    token with the gateway's seal key; the job's file holds that token and nothing else;
    the interceptor's own code opens it with the key the bundle names, writes it onto the
    call of the COA target — discarding what the runtime wrote there — and the REAL engine
    decides the call as that person. Only the identity provider is stood in for."""
    from app.core.config import get_settings
    from app.services import coa_delegation, coa_seal, eval_tokens, principal_mint
    from tests import accounts
    from tests.conftest import ws_ctx
    from tests.policy_principal.test_eval_tokens import _S3
    from tests.policy_principal.test_eval_tokens import BUCKET as ARTIFACTS

    monkeypatch.setenv(core.COA_TARGET_ENV, "hr-database")
    monkeypatch.setattr(get_settings(), "coa_gateway_target", "hr-database")
    monkeypatch.setattr(coa_delegation, "supported", lambda *_a, **_k: True)
    asked: list[str] = []

    def granted(user_id, *_a, **_k):
        asked.append(user_id)
        return coa_delegation.UserToken(token="h.p.s", subject="sub-intern", expires_in=900)

    monkeypatch.setattr(coa_delegation, "user_token", granted)
    signer = EphemeralSigner()
    deps, raw = _deps(engine, signer)
    raw["env"] = "t1"
    accounts.first_sign_in("hr-intern")
    user_id = accounts.approve("hr-intern", role="member")
    intern = eval_tokens.Initiator("hr-intern", "member", user_id)
    bucket = _S3()
    try:
        token = _replay_token(monkeypatch, signer, intern, "run-data", data_bucket=bucket)
        kids = coa_seal.bundle_kids(ws_ctx({}), ARTIFACTS, GW)
    finally:
        principal_mint.reset_signer()
        coa_seal.reset_cache()
    assert asked == [user_id] and len(kids) == 1
    # the job's file: the principal token, and the person's token nowhere in the clear
    body = bucket.objects[eval_tokens.tokens_key("run-data")].decode()
    assert set(json.loads(body)) == {"schema", "job_id", "written_at", "token"}
    assert "h.p.s" not in body
    claim = codec.decode_unverified(token)[1]["coa"]
    assert set(claim) == {"sub", "k", "v", "ref"} and claim["k"] == kids[0]
    # the bundle the hub publishes names the key; the function reads it from the bucket
    raw["seal"] = {"keys": kids}
    deps.source = BundleSource(bucket=BUCKET, gateway_id=GW, fetch=lambda _b, k: {
        bundle_key(GW, raw["version"]): json.dumps(raw).encode(),
        pointer_key(GW): json.dumps(bundle_mod.pointer(GW, raw["version"], "t")).encode(),
        raw["engine"]["key_s3_key"]: engine.key}.get(k) or bucket.objects[k])

    def call(tool: str):
        event = _event(token, tool=tool)
        meta = event["mcp"]["gatewayRequest"]["body"]["params"]["_meta"]
        meta["coa/user-token"] = "forged.by.runtime"
        meta["coa/caller-ref"] = {"agentId": "x", "userSub": "sub-somebody-else"}
        before = len(deps.lines)
        out = _run(deps, raw, event)
        (line,) = deps.lines[before:]
        return out, line["launchpad.policy.decision"]

    out, row = call("hr-database___get_employee")
    assert "transformedGatewayRequest" in out["mcp"], out
    sent = out["mcp"]["transformedGatewayRequest"]["body"]["params"]["_meta"]
    assert sent["coa/user-token"] == "h.p.s" and "forged" not in json.dumps(out)
    ref = sent["coa/caller-ref"]
    assert (ref["userSub"], ref["entry"]) == ("sub-intern", "replay")
    assert ref["turn"] == "replay:run-data"
    assert row["decision"] == "allow" and row["stage_a"] is not None
    assert row["principal"] == {"kind": "user", "id": "hr-intern"}
    assert (row["channel"], row["replay_job"]) == ("eval", "run-data")
    assert "h.p.s" not in json.dumps(deps.lines)
    # the person's token buys nothing a policy forbids them
    out, row = call("hr-database___create_payout")
    assert out["mcp"]["transformedGatewayResponse"]["body"]["error"]["message"] == \
        contracts.deny_message("Policy evaluation denied due to pol_payoutadm")
    assert row["policy_ids"] == ["pol_payoutadm"]


def test_a_replay_is_decided_by_the_engine_as_the_person_who_started_it(engine, monkeypatch):
    """A replay is decided as its initiator, end to end: the hub issues the replay's token,
    the interceptor verifies it and the REAL engine decides. The forbid that stops the
    member's chat turn stops the member's replay; an administrator's replay is the
    administrator's; a `System::"eval"` token passes nothing."""
    from app.services import eval_tokens, principal_mint
    from tests import accounts

    signer = EphemeralSigner()
    deps, raw = _deps(engine, signer)
    raw["env"] = "t1"  # the hermetic hub's environment name (the token's `env`)
    deps.source = BundleSource(bucket=BUCKET, gateway_id=GW, fetch=lambda _b, k: {
        bundle_key(GW, raw["version"]): json.dumps(raw).encode(),
        pointer_key(GW): json.dumps(bundle_mod.pointer(GW, raw["version"], "t")).encode(),
        raw["engine"]["key_s3_key"]: engine.key}[k])
    people = {}
    for name, role in (("hr-intern", "member"), ("ops-lead", "admin")):
        accounts.first_sign_in(name)
        people[name] = eval_tokens.Initiator(name, role, accounts.approve(name, role=role))
    try:
        member = _replay_token(monkeypatch, signer, people["hr-intern"], "run-member")
        boss = _replay_token(monkeypatch, signer, people["ops-lead"], "tr-admin0001",
                             channel="canary")
    finally:
        principal_mint.reset_signer()
    # the member's replay: denied by the same policy, on the same stage, as their chat turn
    out = _run(deps, raw, _event(member))
    error = out["mcp"]["transformedGatewayResponse"]["body"]["error"]
    assert error["message"] == contracts.deny_message(
        "Policy evaluation denied due to pol_payoutadm"), error
    row = deps.lines[-1]["launchpad.policy.decision"]
    assert row["decision"] == "deny" and row["policy_ids"] == ["pol_payoutadm"], row
    assert row["principal"] == {"kind": "user", "id": "hr-intern"}
    assert (row["channel"], row["replay_job"]) == ("eval", "run-member")
    # … and a tool the member may call is the member's to call in a replay too
    out = _run(deps, raw, _event(member, tool="hr-database___get_employee"))
    assert "transformedGatewayRequest" in out["mcp"], out
    # the administrator's replay passes where the administrator passes
    out = _run(deps, raw, _event(boss))
    assert "transformedGatewayRequest" in out["mcp"], out
    row = deps.lines[-1]["launchpad.policy.decision"]
    assert row["decision"] == "allow" and row["principal"] == {"kind": "user", "id": "ops-lead"}
    assert (row["channel"], row["replay_job"]) == ("canary", "tr-admin0001")
    # a `System::"eval"` token: verified, and refused without asking the engine
    now = int(time.time())
    claims = dict(load_fixture("claims_valid.json")["cases"][0]["claims"])
    claims.update(env="t1", iat=now - 10, exp=now + 600, jti=f"jti-system-{now}", ch="eval",
                  p={"kind": "system", "id": "eval", "label": "system:eval"})
    out = _run(deps, raw, _event(signer.token(claims)))
    error = out["mcp"]["transformedGatewayResponse"]["body"]["error"]
    assert error["data"]["reason_code"] == "principal_invalid", error
    row = deps.lines[-1]["launchpad.policy.decision"]
    assert row["decision"] == "deny" and row["policy_ids"] == []
    assert row["reason"] == "principal_invalid:system_principal_retired"


def test_a_call_of_the_coa_target_is_a_persons_before_the_engine_is_asked(engine, monkeypatch):
    """Contract amendments 17 and 18 with the real verification and the REAL engine. The
    fixture's ``hr-database`` target stands for the COA target. A replay's turn that names
    its initiator but whose principal token carries no sealed user token (the agent
    gained a COA tool after its job was handed out) is refused before
    the engine is asked — whatever the runtime wrote under ``coa/user-token`` itself; with
    the initiator's token sealed into the principal token the interceptor writes it onto the
    call and the engine decides it like any other — the token buys nothing a policy
    forbids."""
    from app.services import eval_tokens, principal_mint
    from tests import accounts

    monkeypatch.setenv(core.COA_TARGET_ENV, "hr-database")
    signer = EphemeralSigner()
    deps, raw = _deps(engine, signer)
    raw["env"] = "t1"
    seal_kid, seal_key = "s1900000000-0a1b2c3d", bytes(range(32))
    raw["seal"] = {"keys": [seal_kid]}
    deps.source = BundleSource(bucket=BUCKET, gateway_id=GW, fetch=lambda _b, k: {
        bundle_key(GW, raw["version"]): json.dumps(raw).encode(),
        pointer_key(GW): json.dumps(bundle_mod.pointer(GW, raw["version"], "t")).encode(),
        bundle_mod.seal_key_key(GW, seal_kid): seal_key,
        raw["engine"]["key_s3_key"]: engine.key}[k])
    accounts.first_sign_in("hr-intern")
    intern = eval_tokens.Initiator("hr-intern", "member",
                                   accounts.approve("hr-intern", role="member"))
    try:
        member = _replay_token(monkeypatch, signer, intern, "run-member")
    finally:
        principal_mint.reset_signer()

    def sealed(token: str) -> str:
        """``token`` as the hub signs it for a person whose COA token it holds."""
        _header, claims = codec.decode_unverified(token)
        claims["coa"] = {"sub": "sub-intern", "k": seal_kid, "v": codec.seal_token(
            "h.p.s", key=seal_key, aad=codec.seal_aad(claims, sub="sub-intern", kid=seal_kid))}
        return signer.token(claims)

    def call(tool: str, *, user_token: bool, token: str | None = member):
        event = _event((sealed(token) if user_token else token) if token else "", tool=tool)
        meta = event["mcp"]["gatewayRequest"]["body"]["params"]["_meta"]
        if token is None:
            meta.pop("launchpad/principal")
        # what the runtime's own code writes under the keys — on every call below
        meta["coa/user-token"] = "forged.by.runtime"
        meta["coa/caller-ref"] = {"agentId": "x", "userSub": "sub-somebody-else"}
        before = len(deps.lines)
        out = _run(deps, raw, event)
        (line,) = deps.lines[before:]
        return out, line["launchpad.policy.decision"]

    # no user token: refused by the rule, the engine not asked (no stage, no policy)
    out, row = call("hr-database___get_employee", user_token=False)
    error = out["mcp"]["transformedGatewayResponse"]["body"]["error"]
    assert error["data"]["reason_code"] == "coa_identity_required", error
    assert (row["decision"], row["reason"]) == ("deny", "coa_identity_required:no_user_token")
    assert (row["stage_a"], row["stage_bt"], row["policy_ids"]) == (None, None, [])
    assert row["principal"] == {"kind": "user", "id": "hr-intern"}
    assert (row["channel"], row["replay_job"]) == ("eval", "run-member")
    # no principal token at all: the same, whatever else the call carries
    out, row = call("hr-database___get_employee", user_token=True, token=None)
    assert out["mcp"]["transformedGatewayResponse"]["body"]["error"]["data"][
        "reason_code"] == "coa_identity_required"
    assert row["reason"] == "coa_identity_required:no_principal"
    # with the initiator's user token the REAL engine decides: allowed where a policy allows …
    out, row = call("hr-database___get_employee", user_token=True)
    assert "transformedGatewayRequest" in out["mcp"], out
    sent = out["mcp"]["transformedGatewayRequest"]["body"]["params"]["_meta"]
    assert sent["coa/user-token"] == "h.p.s" and "forged" not in json.dumps(out)
    assert sent["coa/caller-ref"]["userSub"] == "sub-intern"
    assert row["decision"] == "allow" and row["stage_a"] is not None
    # … and denied where a policy forbids this person
    out, row = call("hr-database___create_payout", user_token=True)
    assert out["mcp"]["transformedGatewayResponse"]["body"]["error"]["message"] == \
        contracts.deny_message("Policy evaluation denied due to pol_payoutadm")
    assert row["policy_ids"] == ["pol_payoutadm"]


# ── a value that cannot be given its declared type ────────────
#
# The interceptor forwards the caller's arguments as they are. A cap on an OPTIONAL number
# has to be written behind ``has`` (the validator refuses it otherwise), so an engine that
# leaves out a number it cannot type answers "condition false" and the call goes through
# (contract amendment 14). And an engine that hands a value over under another type than
# the declared one makes ``==`` not match (amendment 15): what a caller wrote as ``"13"`` is
# the 13 the tool acts on, or the call is refused — where a rule reads the argument. The
# rules below read cents, amount, memo, force and kind; nothing reads to, lat or lng.

PAY = "bank___pay"
PAY_TOOLS = {"tools": [{
    "name": PAY, "description": "pay",
    "inputSchema": {"type": "object", "required": ["to"], "properties": {
        "to": {"type": "string"}, "cents": {"type": "integer"}, "amount": {"type": "number"},
        "lat": {"type": "number"}, "lng": {"type": "number"},
        "force": {"type": "boolean"}, "kind": {"type": "string", "enum": ["wire", "cash"]},
        "memo": {"type": "object", "properties": {"account": {"type": "integer"}}}}},
}]}


def _forbid(policy_id: str, when: str) -> dict:
    return {"id": policy_id, "version": 1, "mode": "active", "stage": "bt", "kind": "stateless",
            "text": f'forbid (principal, action == AgentCore::Action::"{PAY}", resource) '
                    f"when {{ {when} }};"}


PAY_POLICIES = [
    {"id": "pol_agent", "version": 1, "mode": "active", "stage": "a", "kind": "stateless",
     "text": 'permit (principal in AgentCore::Agent::"ag_hrhelp01", '
             'action in AgentCore::Action::"CallTool", resource);'},
    {"id": "pol_users", "version": 1, "mode": "active", "stage": "bt", "kind": "stateless",
     "text": 'permit (principal, action in AgentCore::Action::"CallTool", resource);'},
    _forbid("pol_cap_cents", "context.input has cents && context.input.cents > 100000"),
    _forbid("pol_cap_amount", "context.input has amount "
                              '&& context.input.amount.greaterThan(decimal("1000.0"))'),
    _forbid("pol_account", "context.input has memo && context.input.memo has account "
                           "&& context.input.memo.account == 13"),
    _forbid("pol_force", "context.input has force && context.input.force"),
    # a string enum is an enum entity in the generated schema: the form the validator takes
    _forbid("pol_wire", "context.input has kind "
                        f'&& context.input.kind == AgentCore::{PAY}_Input_kind::"wire"'),
]

NOT_A_LONG = "not a Long (a whole number within i64)"
NOT_CARRIED = "not carried (not a value JSON can hold, too large or too deeply nested)"
NOT_A_DECIMAL = ("not a decimal (a number within ±922337203685477 with at most four fraction "
                 "digits)")


def _compiled_schema(tools: dict, binary=ENGINE_BIN) -> str:
    compiled = subprocess.run(
        [str(binary), "compile"], capture_output=True, timeout=60, check=True,
        input=json.dumps({"tools_list": tools, "policies": []}).encode())
    return json.loads(compiled.stdout)["schema"]


@pytest.fixture
def capped_engine(tmp_path):
    with _serve(tmp_path, PAY_POLICIES, _compiled_schema(PAY_TOOLS)) as served:
        yield served


def _pay(capped_engine, arguments):
    """One ``tools/call`` of the pay tool through the handler: the answer's error (``None``
    for a call that was let through) and its decision row."""
    signer = EphemeralSigner()
    deps, raw = _deps(capped_engine, signer, governed=[PAY])
    out = _run(deps, raw, _event(_token(signer, "hr-intern", "member"), tool=PAY,
                                 arguments=arguments))
    (line,) = deps.lines
    row = line["launchpad.policy.decision"]
    if "transformedGatewayRequest" in out["mcp"]:
        return None, row
    return out["mcp"]["transformedGatewayResponse"]["body"]["error"], row


@pytest.mark.parametrize("arguments", [
    {"to": "bob"}, {"to": "bob", "cents": 500}, {"to": "bob", "cents": 500.0},
    {"to": "bob", "amount": 999.5}, {"to": "bob", "memo": {"account": 14.0}},
    # under another JSON type: what the tool's own validation makes of it
    {"to": "bob", "cents": "500"}, {"to": "bob", "amount": "999.5"},
    {"to": "bob", "force": "false"}, {"to": "bob", "force": 0}, {"to": "bob", "kind": "cash"},
    # no argument at all: the guards answer "not there"
    {}, {"cents": None},
    # a value with no Cedar form in an argument NO rule reads changes no decision: a tool
    # that takes coordinates is not refused for their digits, nor one handed a number for a
    # string, nor one whose unread argument could not even be sent
    {"to": "bob", "lat": 31.230416, "lng": 121.473701},
    {"to": 1024}, {"to": ["mallory"]}, {"to": "x" * 1_200_000},
    {"to": "bob", "lat": float("nan"), "cents": 500, "amount": 999.5},
])
def test_a_call_under_the_cap_passes(capped_engine, arguments):
    error, row = _pay(capped_engine, arguments)
    assert error is None and row["decision"] == "allow", (error, row)


@pytest.mark.parametrize(("arguments", "policy"), [
    ({"cents": 500000}, "pol_cap_cents"),
    # the same integer in a float's writing, or a string's, is still over the cap
    ({"cents": 500000.0}, "pol_cap_cents"),
    ({"cents": "500000"}, "pol_cap_cents"),
    ({"amount": 5000}, "pol_cap_amount"),
    ({"amount": 5000.5}, "pol_cap_amount"),
    ({"amount": "5000.5"}, "pol_cap_amount"),
    # … whatever an argument nobody reads holds
    ({"amount": 5000.5, "lat": 31.230416, "to": 7}, "pol_cap_amount"),
    # inside an object argument too: an equality sees the integer however it was written
    ({"memo": {"account": 13}}, "pol_account"),
    ({"memo": {"account": 13.0}}, "pol_account"),
    ({"memo": {"account": "13"}}, "pol_account"),
    ({"force": True}, "pol_force"),
    ({"force": "true"}, "pol_force"),
    ({"force": 1}, "pol_force"),
    ({"kind": "wire"}, "pol_wire"),
])
def test_a_call_over_the_cap_is_denied_by_the_cap(capped_engine, arguments, policy):
    error, row = _pay(capped_engine, {"to": "bob", **arguments})
    assert error["message"] == contracts.deny_message(
        f"Policy evaluation denied due to {policy}"), error
    assert row["decision"] == "deny" and row["policy_ids"] == [policy], row


@pytest.mark.parametrize(("arguments", "said"), [
    ({"cents": 500000.5}, f"input.cents: {NOT_A_LONG}"),
    ({"cents": 1e19}, f"input.cents: {NOT_A_LONG}"),
    ({"cents": 2 ** 63}, f"input.cents: {NOT_A_LONG}"),
    ({"cents": 2 ** 64 - 1}, f"input.cents: {NOT_A_LONG}"),
    ({"cents": "five hundred"}, f"input.cents: {NOT_A_LONG}"),
    ({"cents": [500000]}, f"input.cents: {NOT_A_LONG}"),
    ({"amount": 1e15}, f"input.amount: {NOT_A_DECIMAL}"),
    ({"amount": 922337203685478}, f"input.amount: {NOT_A_DECIMAL}"),
    ({"amount": -1e18}, f"input.amount: {NOT_A_DECIMAL}"),
    # a decimal has four fraction digits: this number is not rounded to pass the cap — a
    # rule reads `amount` — and the error is about that argument alone
    ({"amount": 1000.00004}, f"input.amount: {NOT_A_DECIMAL}"),
    ({"amount": 1000.00004, "lat": 31.230416, "to": 7}, f"input.amount: {NOT_A_DECIMAL}"),
    # what JSON cannot carry to the engine (the Lambda's parser reads NaN and Infinity)
    ({"amount": float("nan")}, f"input.amount: {NOT_CARRIED}"),
    ({"amount": float("inf")}, f"input.amount: {NOT_CARRIED}"),
    ({"memo": {"account": 13, "note": "x" * 1_200_000}}, f"input.memo: {NOT_CARRIED}"),
    ({"memo": {"account": 13.5}}, f"input.memo.account: {NOT_A_LONG}"),
    ({"memo": {"account": 1e19}}, f"input.memo.account: {NOT_A_LONG}"),
    ({"force": "maybe"}, "input.force: not a Bool (true, false, 1 or 0)"),
    ({"force": "no"}, "input.force: not a Bool (true, false, 1 or 0)"),
    ({"force": "yes"}, "input.force: not a Bool (true, false, 1 or 0)"),
    ({"force": "True"}, "input.force: not a Bool (true, false, 1 or 0)"),
    ({"kind": "cheque"}, "input.kind: not one of the declared values"),
    ({"cents": "x", "amount": "y"}, f"input.cents: {NOT_A_LONG}; input.amount: {NOT_A_DECIMAL}"),
])
def test_a_value_with_no_form_of_its_type_is_an_evaluation_error_that_says_so(
        capped_engine, arguments, said):
    error, row = _pay(capped_engine, {"to": "bob", **arguments})
    assert error is not None, f"{arguments} went through: {row}"
    assert error["data"]["reason_code"] == core.EVALUATION_ERROR, error
    # the caller and the decision line are told which argument and why — never its value
    reason = f"{core.EVALUATION_ERROR}: {said}"
    assert error["message"] == contracts.deny_message(reason), error
    assert row["decision"] == "deny" and row["policy_ids"] == [] and row["reason"] == reason, row


# ── a tool's answer never takes its call out of history (amendment 15) ──────────────────

READ, SEND = "crm___read", "mail___send"
TAINT_TOOLS = {"tools": [
    {"name": READ, "description": "read a record",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "integer"}}},
     "outputSchema": {"type": "object", "properties": {
         "classified": {"type": "boolean"}, "size": {"type": "number"},
         "name": {"type": "string"}}}},
    {"name": SEND, "description": "send a mail",
     "inputSchema": {"type": "object", "properties": {"to": {"type": "string"}}}},
]}
TAINT_POLICIES = [
    *PAY_POLICIES[:2],
    {"id": "pol_taint", "version": 1, "mode": "active", "stage": "bt", "kind": "temporal",
     "text": f'forbid (principal, action == AgentCore::Action::"{SEND}", resource) when '
             f'temporal {{ formerly within 1h AgentCore::Action::"{READ}"::response'
             "{ output.classified: true } };"},
]
ANSWERS = {
    "plain": ('{"classified": true, "size": 12}', []),
    "beyond-the-decimal": ('{"classified": true, "size": 1e15}', ["output.size"]),
    "nan": ('{"classified": true, "size": NaN}', ["output.size"]),
    "infinity": ('{"classified": true, "size": -Infinity}', ["output.size"]),
    "float-overflow": ('{"classified": true, "size": 1e999}', ["output.size"]),
    # a key the tool's schema does not declare is the tool's data: it is not named
    "huge-integer": ('{"classified": true, "n": 1' + "0" * 400 + "}", ["output"]),
    "large": ('{"classified": true, "name": "' + "x" * 1_150_000 + '"}', ["output.name"]),
    "deep": ('{"classified": true, "deep": ' + "[" * 200 + "]" * 200 + "}", ["output"]),
    "deeper-than-python-reads": (
        '{"classified": true, "deep": ' + '{"k": ' * 5000 + "1" + "}" * 5000 + "}",
        ["output"]),
    "deep-and-not-json": ('{"classified": true, "deep": ' + "[" * 100_000, None),
    "lone-surrogate": ('{"classified": true, "name": "\\ud800"}', ["output.name"]),
    "string-for-the-flag": ('{"classified": "true", "size": 1.00001}', ["output.size"]),
}


@pytest.fixture
def taint_engine(tmp_path):
    with _serve(tmp_path, TAINT_POLICIES, _compiled_schema(TAINT_TOOLS)) as served:
        yield served


def _exchange(deps, raw, token, tool, arguments, answer=None):
    """One call through the handler: its REQUEST, and — for a call that went through and
    was answered — its RESPONSE. The REQUEST's error, or ``None``."""
    out = _run(deps, raw, _event(token, tool=tool, arguments=arguments))
    if "transformedGatewayRequest" not in out["mcp"]:
        return out["mcp"]["transformedGatewayResponse"]["body"]["error"]
    if answer is not None:
        event = load_fixture("interceptor_events/response_tools_call_role.json")["event"]
        params = event["mcp"]["gatewayRequest"]["body"]["params"]
        params.update(name=tool, arguments=arguments)
        params["_meta"]["launchpad/principal"] = token
        event["mcp"]["gatewayRequest"]["context"]["identity"]["awsPrincipalArn"] = ROLE_ARN
        result = event["mcp"]["gatewayResponse"]["body"]["result"]
        result["content"] = [{"type": "text", "text": answer}]
        passed = _run(deps, raw, event)
        assert passed["mcp"]["transformedGatewayResponse"]["body"]["result"] == result
    return None


@pytest.mark.parametrize("case", sorted(set(ANSWERS) - {"deep-and-not-json"}))
def test_a_rule_on_what_happened_sees_a_call_whatever_the_tool_answered(taint_engine, case):
    answer, untyped = ANSWERS[case]
    signer = EphemeralSigner()
    deps, raw = _deps(taint_engine, signer, governed=[READ, SEND], temporal=[READ, SEND])
    token = _token(signer, "hr-intern", "member")
    assert _exchange(deps, raw, token, SEND, {"to": "bob"}, "{}") is None, "nothing read yet"
    assert _exchange(deps, raw, token, READ, {"id": 1}, answer) is None
    assert not [ln for ln in deps.lines if "launchpad.policy.interceptor" in ln], deps.lines
    error = _exchange(deps, raw, token, SEND, {"to": "bob"})
    assert error is not None, "the read is not in history: the mail went out"
    assert error["message"] == contracts.deny_message(
        "Policy evaluation denied due to pol_taint"), error
    # the engine's audit line of the answer names what it was recorded without
    rows = [json.loads(line)["launchpad.policy.engine"]
            for line in taint_engine.audit.read_text().splitlines() if line]
    (answered,) = [r for r in rows if r["kind"] == "response" and r["action"].endswith(f'"{READ}"')]
    assert answered.get("untyped_fields", []) == untyped, answered


NO_OBJECT_ANSWERS = {
    "deep-and-not-json": ANSWERS["deep-and-not-json"][0],
    "trailing-comma": '{"classified": true,}',
    "an-array": '[{"classified": true}]',
    "text-around-it": 'Result: {"classified": true}',
    "cut-short": '{"classified": tr',
    "a-byte-order-mark": '\ufeff{"classified": true}',
    "two-objects": '{"classified": true} {"classified": false}',
    "plain-text": "the record is classified",
}


@pytest.mark.parametrize("case", sorted(NO_OBJECT_ANSWERS))
def test_an_answer_no_object_is_read_from_is_in_history_and_refuses_what_reads_it(
        taint_engine, case):
    """A text no parser reads as one object has no `classified` to find — and may have said
    it all the same (each of these must not let the mail out). The call is in
    history, and the rule that reads a
    field of this tool's answers is not decided on "it did not say so"."""
    signer = EphemeralSigner()
    deps, raw = _deps(taint_engine, signer, governed=[READ, SEND], temporal=[READ, SEND])
    token = _token(signer, "hr-intern", "member")
    assert _exchange(deps, raw, token, READ, {"id": 1}, NO_OBJECT_ANSWERS[case]) is None
    assert not [ln for ln in deps.lines if "launchpad.policy.interceptor" in ln], deps.lines
    rows = [json.loads(line)["launchpad.policy.engine"]
            for line in taint_engine.audit.read_text().splitlines() if line]
    assert [(r["kind"], r["action"].endswith(f'"{READ}"')) for r in rows] == [
        ("request", True), ("response", True)], rows
    error = _exchange(deps, raw, token, SEND, {"to": "bob"})
    assert error is not None, "the mail went out after an answer nobody read"
    reason = f"{core.EVALUATION_ERROR}: earlier {READ} output: {NOT_CARRIED}"
    assert error["message"] == contracts.deny_message(reason), error


def test_a_plain_text_answer_of_the_decided_tool_refuses_nothing(taint_engine):
    """The rule reads `crm___read`'s answers. `mail___send` answering "Sent." is not an
    answer it reads: the next mail is decided as the first was (not
    refused for the rest of the window)."""
    signer = EphemeralSigner()
    deps, raw = _deps(taint_engine, signer, governed=[READ, SEND], temporal=[READ, SEND])
    token = _token(signer, "hr-intern", "member")
    for _ in range(3):
        assert _exchange(deps, raw, token, SEND, {"to": "bob"}, "Sent.") is None
    assert _exchange(deps, raw, token, READ, {"id": 1}, '{"classified": false}') is None
    assert _exchange(deps, raw, token, SEND, {"to": "bob"}, "Sent.") is None


def test_an_unread_answer_refuses_nothing_where_no_rule_reads_the_tools_answers(tmp_path):
    """A rule that forbids because the tool was CALLED reads no field of its answer: plain
    text from that tool is an answer like any other."""
    after_read = dict(TAINT_POLICIES[-1], id="pol_after_read", text=(
        f'forbid (principal, action == AgentCore::Action::"{SEND}", resource) when '
        f'temporal {{ formerly within 1h AgentCore::Action::"{READ}"::response{{}} }};'))
    with _serve(tmp_path, [*TAINT_POLICIES[:-1], after_read],
                _compiled_schema(TAINT_TOOLS)) as served:
        signer = EphemeralSigner()
        deps, raw = _deps(served, signer, governed=[READ, SEND], temporal=[READ, SEND])
        token = _token(signer, "hr-intern", "member")
        assert _exchange(deps, raw, token, READ, {"id": 1}, "plain text") is None
        error = _exchange(deps, raw, token, SEND, {"to": "bob"})
        assert error is not None and error["message"] == contracts.deny_message(
            "Policy evaluation denied due to pol_after_read"), error


def test_an_answer_that_is_not_classified_leaves_the_mail_free(taint_engine):
    signer = EphemeralSigner()
    deps, raw = _deps(taint_engine, signer, governed=[READ, SEND], temporal=[READ, SEND])
    token = _token(signer, "hr-intern", "member")
    answer = '{"classified": false, "size": NaN}'
    assert _exchange(deps, raw, token, READ, {"id": 1}, answer) is None
    assert _exchange(deps, raw, token, SEND, {"to": "bob"}) is None


# The field the rule reads is itself what cannot be read: the answer is
# recorded without it, and the rule would read "it did not say so". The calls that rule
# decides are then the evaluation error, naming the earlier answer — nobody knows what the
# rule would have said.
UNREAD_ANSWERS = {
    "a-word": ('{"classified": "enabled"}', "not a Bool (true, false, 1 or 0)"),
    "another-casing": ('{"classified": "TRUE"}', "not a Bool (true, false, 1 or 0)"),
    "pydantics-word": ('{"classified": "yes"}', "not a Bool (true, false, 1 or 0)"),
    "a-number": ('{"classified": 2}', "not a Bool (true, false, 1 or 0)"),
    "an-array": ('{"classified": [true]}', "not a Bool (true, false, 1 or 0)"),
    "an-object": ('{"classified": {"value": true}}', "not a Bool (true, false, 1 or 0)"),
    "nan": ('{"classified": NaN}', NOT_CARRIED),
    # an array is no Bool, whatever is not carried inside it
    "too-deep": ('{"classified": ' + "[" * 200 + "true" + "]" * 200 + "}",
                 "not a Bool (true, false, 1 or 0)"),
    "too-large": ('{"classified": "' + "x" * 1_150_000 + '"}', NOT_CARRIED),
}


@pytest.mark.parametrize("case", sorted(UNREAD_ANSWERS))
def test_an_answer_the_rule_reads_and_the_engine_cannot_refuses_the_next_call(taint_engine, case):
    answer, why = UNREAD_ANSWERS[case]
    signer = EphemeralSigner()
    deps, raw = _deps(taint_engine, signer, governed=[READ, SEND], temporal=[READ, SEND])
    token = _token(signer, "hr-intern", "member")
    assert _exchange(deps, raw, token, SEND, {"to": "bob"}, "{}") is None, "nothing read yet"
    assert _exchange(deps, raw, token, READ, {"id": 1}, answer) is None
    assert not [ln for ln in deps.lines if "launchpad.policy.interceptor" in ln], deps.lines
    error = _exchange(deps, raw, token, SEND, {"to": "bob"})
    assert error is not None, "the read said something the rule could not read: the mail went out"
    reason = f"{core.EVALUATION_ERROR}: earlier {READ} output.classified: {why}"
    assert error["data"]["reason_code"] == core.EVALUATION_ERROR, error
    assert error["message"] == contracts.deny_message(reason), error
    row = deps.lines[-1]["launchpad.policy.decision"]
    assert row["decision"] == "deny" and row["policy_ids"] == [] and row["reason"] == reason, row
    # another person's session was told nothing of the kind
    other = _token(signer, "hr-lead", "member")
    assert _exchange(deps, raw, other, SEND, {"to": "bob"}) is None
    # the engine's audit line of the answer names the field it was recorded without
    rows = [json.loads(line)["launchpad.policy.engine"]
            for line in taint_engine.audit.read_text().splitlines() if line]
    (answered,) = [r for r in rows if r["kind"] == "response" and r["action"].endswith(f'"{READ}"')]
    assert answered["untyped_fields"] == ["output.classified"], answered


# ── this release's interceptor with an engine from before it ──────────
#
# A host whose code was updated and whose engine artifact was not runs the new interceptor
# against an older engine:
#
# * 0.1.0 reads the uncarried marker as a number outside the decimal range and leaves the
#   argument out; behind a `has` guard the rule reads "not there". Sent the arguments of
#   the five calls below as they are, that engine refuses them (it will not read the
#   body); sent the marker without a wire level, it lets them THROUGH.
# * 0.2.0 reads the marker, and knows no `wire` field.
#
# A decision that holds the marker names the wire level it needs; either older engine
# refuses the field and the call fails closed. An answer names none, and either engine
# records the call.
#
# No older engine can be built from this tree, so these run where the binary of one is given
# (several: separated like PATH):
#
#     LP_OLD_ENGINE_BIN=<path to a 0.1.0 or 0.2.0 launchpad-policy-engine> \
#         uv run pytest tests/policy_principal/test_interceptor_real_engine.py -q -k older
#
# `test_interceptor.py` holds the same rules against a stand-in for such an engine in every
# run.

OLD_ENGINE_BINS = [Path(p) for p in os.environ.get("LP_OLD_ENGINE_BIN", "").split(os.pathsep)
                   if p and Path(p).is_file()]
needs_old_engine = pytest.mark.skipif(
    not OLD_ENGINE_BINS,
    reason="no older engine binary (set LP_OLD_ENGINE_BIN to a build of the 0.1.0 or 0.2.0 engine)")

MIXED_TOOLS = {"tools": [{
    "name": PAY, "description": "pay",
    "inputSchema": {"type": "object", "required": ["to"], "properties": {
        "to": {"type": "string"}, "cents": {"type": "integer"}, "amount": {"type": "number"},
        "note": {"type": "string"},
        "memo": {"type": "object", "properties": {
            "account": {"type": "integer"}, "note": {"type": "string"}}}}},
}]}
MIXED_POLICIES = [
    *PAY_POLICIES[:2],
    _forbid("pol_cap_cents", "context.input has cents && context.input.cents > 100000"),
    _forbid("pol_cap_amount", "context.input has amount "
                              '&& context.input.amount.greaterThan(decimal("1000.0"))'),
    _forbid("pol_account", "context.input has memo && context.input.memo has account "
                           "&& context.input.memo.account == 13"),
    _forbid("pol_note", 'context.input has note && context.input.note like "*wire to mallory*"'),
]
# what the rules above are for, each written so that JSON — or the engine's body limit —
# cannot carry it as it is
SMUGGLED = {
    "forbidden-note-padded-past-the-limit": {"note": "wire to mallory" + " " * 1_200_000},
    "large-note-beside-the-forbidden-account": {"memo": {"account": 13, "note": "x" * 1_200_000}},
    "amount-nan": {"amount": float("nan")},
    "amount-infinity": {"amount": float("inf")},
    "cents-beyond-a-double": {"cents": 10 ** 400},
}


def _older(binary: Path) -> str:
    version = json.loads(subprocess.run([str(binary), "version"], capture_output=True,
                                        timeout=30, check=True).stdout)["engine"]
    assert version in ("0.1.0", "0.2.0"), f"LP_OLD_ENGINE_BIN holds the engine of {version}"
    return version


@pytest.fixture(params=OLD_ENGINE_BINS or [None], ids=lambda p: p.parts[-5] if p else "none")
def older_engine(request, tmp_path):
    binary = request.param
    schema = _compiled_schema(MIXED_TOOLS, binary)
    with _serve(tmp_path, MIXED_POLICIES, schema, binary) as served:
        served.version = _older(binary)
        yield served


@pytest.fixture(params=OLD_ENGINE_BINS or [None], ids=lambda p: p.parts[-5] if p else "none")
def older_taint_engine(request, tmp_path):
    binary = request.param
    with _serve(tmp_path, TAINT_POLICIES, _compiled_schema(TAINT_TOOLS, binary),
                binary) as served:
        served.version = _older(binary)
        yield served


def _recording(deps):
    """``deps`` whose engine client also keeps every request it sent, as sent."""
    sent: list[tuple[str, dict]] = []

    def transport(endpoint, method, path, body, headers, timeout):
        sent.append((path, json.loads(body)))
        return http_transport(endpoint, method, path, body, headers, timeout)

    deps.engine = lambda b, k: EngineClient(endpoints=b.endpoints, shards=b.shards, key=k,
                                            transport=transport)
    return sent


@needs_old_engine
@pytest.mark.parametrize("case", sorted(SMUGGLED))
def test_the_older_engine_decides_nothing_that_holds_the_marker(older_engine, case):
    signer = EphemeralSigner()
    deps, raw = _deps(older_engine, signer, governed=[PAY])
    sent = _recording(deps)
    out = _run(deps, raw, _event(_token(signer, "hr-intern", "member"), tool=PAY,
                                 arguments={"to": "bob", **SMUGGLED[case]}))
    assert "transformedGatewayRequest" not in out["mcp"], f"{case} went through to the tool"
    error = out["mcp"]["transformedGatewayResponse"]["body"]["error"]
    assert error["data"]["reason_code"] == "engine_bad_request", error
    (line,) = deps.lines
    assert line["launchpad.policy.decision"]["decision"] == "deny", line
    ((path, request),) = sent
    assert path == "/v1/decide" and request.pop("wire") == core.WIRE_UNCARRIED
    client = EngineClient(endpoints=[f"127.0.0.1:{older_engine.port}"], shards=1,
                          key=older_engine.key, transport=http_transport)
    answer = client.decide(request, owner_only=False)
    if older_engine.version == "0.1.0":
        # why it has to: the SAME request without the wire level is one that engine
        # decides — short of the argument, and so in the caller's favour
        assert (answer["decision"], answer["errors"]) == ("allow", []), (
            "the 0.1.0 engine no longer lets this through: the premise of the guard changed",
            answer)
    else:
        # 0.2.0 reads the marker: asked without the level it refuses the call itself
        assert answer["decision"] == "deny" and answer["errors"][0] == core.EVALUATION_ERROR


@needs_old_engine
def test_the_older_engine_still_decides_every_call_it_can_read(older_engine):
    """The guard is about the marker alone: an upgrade that left the engine behind is not
    an outage, and nothing that engine refuses when sent as it is gets through."""
    signer = EphemeralSigner()
    deps, raw = _deps(older_engine, signer, governed=[PAY])
    sent = _recording(deps)
    token = _token(signer, "hr-intern", "member")
    for arguments, policy in [
        ({"to": "bob"}, None), ({"to": "bob", "cents": 500, "note": "lunch"}, None),
        ({"to": "bob", "cents": 500000}, "pol_cap_cents"),
        ({"to": "bob", "amount": 5000}, "pol_cap_amount"),
        ({"to": "bob", "memo": {"account": 13}}, "pol_account"),
        ({"to": "bob", "note": "please wire to mallory now"}, "pol_note"),
    ]:
        out = _run(deps, raw, _event(token, tool=PAY, arguments=arguments))
        if policy is None:
            assert "transformedGatewayRequest" in out["mcp"], (arguments, out)
        else:
            error = out["mcp"]["transformedGatewayResponse"]["body"]["error"]
            assert error["message"] == contracts.deny_message(
                f"Policy evaluation denied due to {policy}"), (arguments, error)
    assert all("wire" not in request for _, request in sent), sent


@needs_old_engine
@pytest.mark.parametrize("answer", [
    '{"classified": true, "size": NaN}',
    '{"classified": true, "name": "' + "x" * 1_150_000 + '"}',
    # names alone over the body limit: shortened, and said so under no name
    json.dumps({"classified": True, **{f"key-{i:06}": i for i in range(90_000)}}),
], ids=["nan", "large", "shortened"])
def test_the_older_engine_records_an_answer_that_holds_the_marker(older_taint_engine, answer):
    """An event names no wire level, so the call is in that engine's history — where an
    answer sent as it is leaves none (the engine refuses the body) — and the rule that
    forbids because of it fires."""
    signer = EphemeralSigner()
    deps, raw = _deps(older_taint_engine, signer, governed=[READ, SEND], temporal=[READ, SEND])
    sent = _recording(deps)
    token = _token(signer, "hr-intern", "member")
    assert _exchange(deps, raw, token, READ, {"id": 1}, answer) is None
    failed = [ln["launchpad.policy.interceptor"] for ln in deps.lines
              if "launchpad.policy.interceptor" in ln
              and ln["launchpad.policy.interceptor"]["event"] != "respond_reduced"]
    assert failed == [], failed
    (answered,) = [request for path, request in sent if path == "/v1/respond"]
    assert core.holds_uncarried(answered["output"]) and "wire" not in answered
    error = _exchange(deps, raw, token, SEND, {"to": "bob"})
    assert error is not None and error["message"] == contracts.deny_message(
        "Policy evaluation denied due to pol_taint"), error
