"""The gateway interceptor Lambda over the recorded event shapes, against the
fake engine (two shards) and a fake S3 (contract
docs/cn/interfaces/policy-principal-contracts.md I1-I4, I7, I8; routing, the fail
matrix). Every emitted audit line, JSON-RPC error and engine request is schema-checked."""

from __future__ import annotations

import ast
import copy
import json
import math
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import jsonschema
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from app.policy import contracts
from app.policy.interceptor import bundle as bundle_mod
from app.policy.interceptor import core, handler
from app.policy.interceptor.bundle import BundleSource, bundle_key, pointer_key
from app.policy.interceptor.engine_client import EngineClient
from tests.policy_principal.conftest import FIXTURES, load_fixture
from tests.policy_principal.fakes import EphemeralSigner, FakeEngine, FakeEngineDown

INTERCEPTOR_DIR = Path(core.__file__).resolve().parent
NOW = load_fixture("claims_valid.json")["now"]
GW = "launchpad-gw-exampleid0"
BUCKET = "launchpad-artifacts-example"
ROLE_ARN = "arn:aws-cn:iam::123456789012:role/launchpad-agent-hr-helpdesk-ab12cd34"
BYOC_ARN = "arn:aws-cn:iam::123456789012:role/launchpad-agent-expense-bot-ef56ab78"
EVAL_ARN = "arn:aws-cn:iam::123456789012:role/launchpad-agent-eval-worker-0a1b2c3d"
PAYOUT = "hr-database___create_payout"
STATELESS_TOOL = "hr-database___list_departments"


def _validator(name: str) -> jsonschema.Draft202012Validator:
    return jsonschema.Draft202012Validator(contracts.load_schema(name))


def _assert_valid(name: str, instance: Any) -> None:
    errors = sorted(_validator(name).iter_errors(instance), key=str)
    assert not errors, f"{name}: {[e.message for e in errors]}"


def _claims(name: str) -> dict[str, Any]:
    case = next(c for c in load_fixture("claims_valid.json")["cases"] if c["name"] == name)
    return copy.deepcopy(case["claims"])


ENGINE_ID = "pe_0123456789ab"  # the fixture bundle's attached policy engine (= Dogwood set key)
_ATTACHMENT_MODES = {"log_only": "LOG_ONLY", "enforce": "ENFORCE"}


def attachment_overrides(attachment: dict[str, Any], overrides: dict[str, Any]) -> dict | None:
    """The tests' own vocabulary over the /3 attachment: ``mode="off"`` or
    ``gateway_interceptor=False`` = no engine attached (``attachment: null``); a lowercase mode
    is spelled the Global way; anything else updates the block."""
    overrides = dict(overrides)
    if overrides.pop("gateway_interceptor", True) is False or overrides.get("mode") == "off":
        return None
    if "mode" in overrides:
        overrides["mode"] = _ATTACHMENT_MODES.get(overrides["mode"], overrides["mode"])
    attachment.update(overrides)
    return attachment


ENGINE_MAX_BODY = 1 << 20  # policy-engine http.rs MAX_BODY_BYTES
ENGINE_MAX_DEPTH = 128  # serde_json's recursion limit


def engine_refuses(body: bytes) -> int | None:
    """The status the real engine answers a body it will not read (``http.rs`` / serde_json):
    413 over 1 MiB; 400 for text that is not UTF-8 JSON — ``NaN`` / ``Infinity`` are not JSON,
    a number beyond a double is "out of range", a lone surrogate is no string — or nested
    deeper than 128."""
    if len(body) > ENGINE_MAX_BODY:
        return 413

    def not_json(name: str):
        raise ValueError(name)

    def number(text: str) -> float:
        value = float(text)
        if math.isinf(value):
            raise ValueError("number out of range")
        return value

    def depth(value: Any) -> int:
        children = (value.values() if isinstance(value, dict)
                    else value if isinstance(value, list) else ())
        return 1 + max((depth(child) for child in children), default=0)

    def strings(value: Any):
        if isinstance(value, dict):
            for key, child in value.items():
                yield key
                yield from strings(child)
        elif isinstance(value, list):
            for child in value:
                yield from strings(child)
        elif isinstance(value, str):
            yield value

    try:
        parsed = json.loads(body.decode("utf-8"), parse_constant=not_json, parse_float=number,
                            parse_int=lambda text: number(text) and int(text))
        for text in strings(parsed):
            text.encode("utf-8")
        if depth(parsed) > ENGINE_MAX_DEPTH:
            return 400
    except (ValueError, RecursionError):
        return 400
    return None


class World:
    """Fake S3 + two fake engine shards + an audit capture, wired into ``core.Deps``."""

    def __init__(self, signer: EphemeralSigner, hmac_key: bytes, **ws_overrides: Any) -> None:
        self.signer = signer
        self.key = hmac_key
        self.engines = [FakeEngine(key=hmac_key, shard=0), FakeEngine(key=hmac_key, shard=1)]
        for engine in self.engines:
            engine.sets[ENGINE_ID] = "ps-17"
        self.objects: dict[tuple[str, str], bytes] = {}
        self.audit: list[dict[str, Any]] = []
        self.requests: list[tuple[str, str, dict[str, Any], float]] = []
        self.refused: list[tuple[str, int]] = []
        # the wire level the engines speak (policy-engine wire.rs WIRE); 1: an engine from
        # before the field, whose request bodies do not know `wire`
        self.engine_wire = 2
        self.s3_down = False
        bundle = load_fixture("gateway_bundle.json")
        bundle["pubkeys"] = {signer.kid: signer.public_spki_b64}
        ws = bundle["attachment"]
        # one governed tool that no temporal policy references (stateless routing)
        ws["governed_actions"].append(f'AgentCore::Action::"{STATELESS_TOOL}"')
        bundle["attachment"] = attachment_overrides(ws, ws_overrides)
        self.publish(bundle)
        self.source = BundleSource(bucket=BUCKET, gateway_id=GW, fetch=self.fetch,
                                   clock=lambda: 0.0)
        self.deps = core.Deps(source=self.source, engine=self.engine, audit=self.audit.append,
                              clock=lambda: float(NOW))

    def publish(self, bundle: dict[str, Any]) -> None:
        _assert_valid("gateway_bundle", bundle)
        self.bundle = bundle
        version = bundle["version"]
        self.objects[(BUCKET, bundle_key(GW, version))] = json.dumps(bundle).encode()
        current = bundle_mod.pointer(GW, version, "2026-10-26T14:00:00+00:00")
        _assert_valid("gateway_bundle_pointer", current)
        self.objects[(BUCKET, pointer_key(GW))] = json.dumps(current).encode()
        self.objects[(BUCKET, bundle["engine"]["key_s3_key"])] = self.key

    def fetch(self, bucket: str, key: str) -> bytes:
        if self.s3_down:
            raise ConnectionError("s3 unreachable")
        return self.objects[(bucket, key)]

    def transport(self, endpoint, method, path, body, headers, timeout):
        shard = self.bundle["engine"]["endpoints"].index(endpoint)
        refusal = engine_refuses(body)
        if refusal is not None:
            self.refused.append((path, refusal))
            return refusal, {"code": "bad_request"}
        payload = json.loads(body)
        unknown = self.engine_wire < 2 and "wire" in payload
        if unknown or payload.get("wire", 1) > self.engine_wire:
            # serde `deny_unknown_fields` / engine.rs `wire_level`
            self.refused.append((path, 400))
            return 400, {"code": "bad_request"}
        self.requests.append((path, endpoint, payload, timeout))
        engine = self.engines[shard]
        if engine.slow_s > timeout:
            raise TimeoutError("engine slower than the client budget")
        try:
            return engine.handle(method, path, body, headers, now=float(NOW))
        except FakeEngineDown:
            raise ConnectionRefusedError("down") from None

    def engine(self, bundle, key) -> EngineClient:
        return EngineClient(endpoints=bundle.endpoints, shards=bundle.shards, key=key,
                            transport=self.transport, clock=lambda: float(NOW))

    def set_rule(self, rule) -> None:
        for engine in self.engines:
            engine.rule = rule

    def token(self, claims: dict[str, Any] | None = None) -> str:
        return self.signer.token(claims or _claims("user_member_chat"))

    def run(self, event: dict[str, Any]) -> dict[str, Any]:
        context = SimpleNamespace(aws_request_id="lambda-req-1", client_context=SimpleNamespace(
            custom={"GATEWAY_ARN": self.bundle["gateway_arn"], "REQUEST_ID": "gw-req-1"}))
        out = handler.handle(event, context, self.deps)
        assert '"eyJ' not in json.dumps(self.audit), "a token (JWS) reached the audit"
        for line in self.audit:
            if "launchpad.policy.decision" in line:
                _assert_valid("audit_decision_line", line)
        for path, _, payload, _ in self.requests:
            if path == "/v1/decide":
                _assert_valid("engine_decide_request", payload)
            elif path == "/v1/respond":
                _assert_valid("engine_respond_request", payload)
        return out

    def decisions(self) -> list[dict[str, Any]]:
        return [line["launchpad.policy.decision"] for line in self.audit
                if "launchpad.policy.decision" in line]


@pytest.fixture
def world(signer, hmac_key) -> World:
    return World(signer, hmac_key)


def call_event(token: str | None, *, tool: str = PAYOUT, arn: str = ROLE_ARN,
               fixture: str = "request_tools_call_role.json") -> dict[str, Any]:
    event = copy.deepcopy(load_fixture(f"interceptor_events/{fixture}")["event"])
    request = event["mcp"]["gatewayRequest"]
    params = request["body"]["params"]
    params["name"] = tool
    params["arguments"] = {"employee_id": "EMP-1024", "amount": 420.0}
    if token is None:
        params["_meta"].pop("launchpad/principal")
    else:
        params["_meta"]["launchpad/principal"] = token
    request["context"]["identity"]["awsPrincipalArn"] = arn
    return event


def error_of(out: dict[str, Any]) -> dict[str, Any] | None:
    response = out["mcp"].get("transformedGatewayResponse")
    if response is None:
        return None
    _assert_valid("jsonrpc_policy_error", response["body"])
    assert response["statusCode"] == 200
    return response["body"]["error"]


def forwarded(out: dict[str, Any]) -> dict[str, Any]:
    body = out["mcp"]["transformedGatewayRequest"]["body"]
    assert "launchpad/principal" not in json.dumps(body), "the token must never reach a target"
    return body


def deny_payout(body):
    return ("allow", "deny") if body["action"].endswith(f'"{PAYOUT}"') else ("allow", "allow")


# ── allow / deny / routing ─────────────────────────────────────────────────


def test_allow_forwards_the_call_without_the_token_and_records_one_line(world):
    out = world.run(call_event(world.token()))
    body = forwarded(out)
    assert body["params"]["_meta"] == {"probe_mode": "pass"}
    assert body["params"]["arguments"] == {"employee_id": "EMP-1024", "amount": 420.0}
    (line,) = world.decisions()
    assert line["decision"] == "allow" and line["principal"] == {"kind": "user", "id": "hr-intern"}
    assert line["input_keys"] == ["amount", "employee_id"]
    assert line["session_psid"] == _claims("user_member_chat")["psid"]
    assert "EMP-1024" not in json.dumps(world.audit), "argument values never reach the audit"


def test_engine_deny_is_globals_text_with_the_determining_policy(world):
    world.set_rule(lambda body: ("allow", "deny"))
    for engine in world.engines:
        engine._decide = _with_determining(engine._decide)  # type: ignore[method-assign]
    error = error_of(world.run(call_event(world.token())))
    assert error["code"] == -32002
    reason = "Policy evaluation denied due to pol_payoutadm"
    assert error["message"] == contracts.deny_message(reason)
    assert error["data"]["stage"] == "bt" and error["data"]["policy_id"] == "pol_payoutadm"
    (line,) = world.decisions()
    assert line["decision"] == "deny" and line["determining"] == ["pol_payoutadm:v2"]
    assert line["decision_id"] == error["data"]["decision_id"]

    from app.services import policy_denials

    assert policy_denials.parse_tool_denial(error["message"]) is not None


def _with_determining(inner):
    def decide(body):
        answer = inner(body)
        answer["determining"] = [{"policy_id": "pol_payoutadm", "version": 2, "mode": "active",
                                  "stage": "bt"}]
        return answer
    return decide


def test_stage_a_deny_without_a_policy_is_the_default_deny_reason(world):
    world.set_rule(lambda body: ("deny", "allow"))
    error = error_of(world.run(call_event(world.token())))
    assert error["message"] == contracts.deny_message(contracts.DEFAULT_DENY_REASON)
    assert error["data"]["stage"] == "a"


def test_temporal_referenced_call_goes_to_the_owner_shard_recorded(world):
    from app.policy.contracts import codec

    world.run(call_event(world.token()))
    claims = _claims("user_member_chat")
    session = codec.session_key("default", claims["psid"], "user", "hr-intern")
    owner = codec.shard_for(session, 2)
    (path, endpoint, payload, timeout), = world.requests
    assert path == "/v1/decide" and payload["record"] is True and payload["session"] == session
    assert endpoint == world.bundle["engine"]["endpoints"][owner] and timeout == 1.5
    assert world.engines[owner].events and not world.engines[1 - owner].events


def test_owner_shard_down_fails_closed_without_failover(world):
    from app.policy.contracts import codec

    claims = _claims("user_member_chat")
    owner = codec.shard_for(codec.session_key("default", claims["psid"], "user", "hr-intern"), 2)
    world.engines[owner].down = True
    error = error_of(world.run(call_event(world.token())))
    assert error["data"]["reason_code"] == "engine_unavailable"
    assert len(world.requests) == 1, "a temporal-referenced call never fails over"


def test_stateless_call_retries_once_on_the_other_shard(world):
    from app.policy.contracts import codec

    claims = _claims("user_member_chat")
    owner = codec.shard_for(codec.session_key("default", claims["psid"], "user", "hr-intern"), 2)
    world.engines[owner].down = True
    out = world.run(call_event(world.token(), tool=STATELESS_TOOL))
    forwarded(out)
    assert [(r[2]["record"], r[3]) for r in world.requests] == [(False, 0.1), (False, 0.05)]
    assert world.requests[1][1] == world.bundle["engine"]["endpoints"][1 - owner]


def test_both_shards_down_fail_closed_for_a_stateless_call(world):
    for engine in world.engines:
        engine.down = True
    error = error_of(world.run(call_event(world.token(), tool=STATELESS_TOOL)))
    assert error["data"]["reason_code"] == "engine_unavailable"


def test_slow_engine_over_budget_fails_closed(world):
    for engine in world.engines:
        engine.slow_s = 2.0  # over the 1500 ms owner budget (raised by the fake transport)
    error = error_of(world.run(call_event(world.token())))
    assert error["data"]["reason_code"] == "engine_unavailable"


@pytest.mark.parametrize("code", ["session_invalidated", "history_lost"])
def test_engine_conflict_is_the_i8_conflict(world, code):
    for engine in world.engines:
        engine.force_error = {"status": 409, "code": code}
    error = error_of(world.run(call_event(world.token())))
    assert error["message"] == contracts.CONFLICT_MESSAGE
    assert error["data"] == {"reason_code": code}


def test_set_mismatch_fails_closed_and_forces_a_bundle_refresh(world):
    for engine in world.engines:
        engine.force_error = {"status": 409, "code": "set_mismatch", "have": "ps-16"}
    fetched = []
    inner = world.fetch
    world.source.fetch = lambda b, k: fetched.append(k) or inner(b, k)
    error = error_of(world.run(call_event(world.token())))
    assert error["data"]["reason_code"] == "temporal_set_mismatch"  # amendment 3
    assert bundle_key(GW, 7) in fetched, "the mismatch reloads the bundle"


def test_target_engine_epoch_drives_request_response_and_session(world):
    claims = _claims("user_member_chat")
    claims.update(tsv=99, generation=2, engine_versions={ENGINE_ID: 3, "pe_other": 19})
    token = world.token(claims)
    world.run(call_event(token))
    world.run(response_event(token))
    requests = [payload for path, _, payload, _ in world.requests if path == "/v1/decide"]
    responses = [payload for path, _, payload, _ in world.requests if path == "/v1/respond"]
    expected_psid = core.codec.psid_for(claims["ws"], claims["sid"], 3, 2)
    expected_session = core.codec.session_key(
        claims["ws"], expected_psid, claims["p"]["kind"], claims["p"]["id"])
    assert requests and responses
    assert requests[-1]["tsv"] == 3
    assert requests[-1]["session"] == responses[-1]["session"] == expected_session
    assert requests[-1]["agent"]["workspace_id"] == claims["ws"]
    assert responses[-1]["agent"] == requests[-1]["agent"]
    # An unrelated engine update must not reset this engine's temporal history.
    claims["engine_versions"]["pe_other"] = 20
    world.run(call_event(world.token(claims)))
    assert world.requests[-1][2]["session"] == expected_session


def test_token_without_target_engine_epoch_requires_a_new_turn(world):
    claims = _claims("user_member_chat")
    claims.update(generation=0, engine_versions={"pe_other": 3})
    result = world.run(call_event(world.token(claims)))
    assert error_of(result)["data"]["reason_code"] == "session_invalidated"
    assert not world.requests


@pytest.mark.parametrize("status, code", [(400, "bad_request"), (401, "unauthorized"),
                                          (503, "unavailable")])
def test_other_engine_errors_fail_closed(world, status, code):
    for engine in world.engines:
        engine.force_error = {"status": status, "code": code}
    error = error_of(world.run(call_event(world.token())))
    assert error["data"]["reason_code"] == f"engine_{code}"


def test_wrong_hmac_key_is_refused_by_the_engine_and_fails_closed(world):
    world.objects[(BUCKET, world.bundle["engine"]["key_s3_key"])] = b"x" * 32
    world.source.refresh(force=True)
    error = error_of(world.run(call_event(world.token())))
    assert error["data"]["reason_code"] == "engine_unauthorized"


# ── principal (I1) ─────────────────────────────────────────────────────────


def test_missing_token_is_principal_missing_before_the_session_check(world):
    """Amendment 3 order: with no token there is no psid, so the deny names the principal."""
    error = error_of(world.run(call_event(None)))
    assert error["message"] == contracts.deny_message("principal_missing")
    assert world.requests == []


EVAL_ROLE = "launchpad-agent-eval-worker-0a1b2c3d"


def test_tokenless_system_agent_in_a_temporal_workspace_is_session_required(world):
    # a system caller the hub did NOT mark exempt (the hub writes none; pins the non-exempt path)
    world.bundle["role_map"][EVAL_ROLE]["exempt"] = False
    world.bundle["version"] = 8
    world.publish(world.bundle)
    world.source.refresh(force=True)
    error = error_of(world.run(call_event(None, arn=EVAL_ARN)))
    assert error == {"code": -32602, "message": "policy_session_required"}
    assert world.requests == []


def test_decide_carries_the_amendment_fields_and_never_a_time(world):
    world.run(call_event(world.token()))
    (_, _, payload, _), = world.requests
    claims = _claims("user_member_chat")
    assert (payload["tsv"], payload["session_started_at"]) == (claims["tsv"], claims["iat"])
    assert payload["context"]["expect"] == {"policy_set_version": "ps-17",
                                            "temporal_set_version": 3}
    assert "system" not in payload["context"] and "now" not in json.dumps(payload["context"])
    assert payload["principal"] == {
        "entity": 'AgentCore::User::"hr-intern"', "parents": ['AgentCore::Role::"member"'],
        "attrs": {"username": "hr-intern", "role": "member", "user_id": "u_hrintern01"}}
    assert payload["action"] == 'AgentCore::Action::"hr-database___create_payout"'
    assert "Launchpad::" not in json.dumps(payload)


def test_missing_token_without_temporal_policies_is_principal_missing(signer, hmac_key):
    world = World(signer, hmac_key, temporal_count=0, temporal_referenced_actions=[])
    error = error_of(world.run(call_event(None)))
    assert error["message"] == contracts.deny_message("principal_missing")
    assert error["data"]["reason_code"] == "principal_missing" and error["data"]["stage"] == "bt"


def test_system_agent_without_token_acts_as_itself(signer, hmac_key):
    world = World(signer, hmac_key, temporal_count=0, temporal_referenced_actions=[])
    world.bundle["role_map"][EVAL_ROLE]["exempt"] = False
    world.bundle["version"] = 8
    world.publish(world.bundle)
    world.source.refresh(force=True)
    forwarded(world.run(call_event(None, arn=EVAL_ARN)))
    (_, _, payload, _), = world.requests
    assert payload["principal"]["entity"] == f'AgentCore::IamEntity::"{EVAL_ARN}"'
    assert payload["record"] is False


def test_system_preset_is_exempt_without_an_engine_call(world):
    """`role_map[*].exempt` is the one mechanism (/3 has no bundle-level
    `exempt_system_presets`; a preset's entry carries `exempt: true`)."""
    forwarded(world.run(call_event(None, arn=EVAL_ARN)))
    assert world.requests == []
    assert world.decisions()[0]["reason"] == "system_exempt"


# ── System principals are exempt ─────


def test_the_hubs_own_system_token_passes_without_an_engine_call(world):
    """The hub itself (`System::"hub"`: its own Gateway reads, a turn it sends for nobody)
    acting through an ORDINARY governed agent: the call is passed with an `allow` row
    `system_exempt` and the engine is never asked — the forbid that denies the member
    (`payout_admin_only`) does not apply to it. The member on the same agent / tool is still
    decided (and denied)."""
    world.set_rule(deny_payout)
    out = world.run(call_event(world.token(_claims("system_hub"))))
    forwarded(out)
    assert error_of(out) is None
    assert world.requests == []
    [row] = world.decisions()
    assert row["decision"] == "allow" and row["reason"] == "system_exempt"
    assert row["principal"] == {"kind": "system", "id": "hub"}
    assert row["channel"] == "system" and row["replay_job"] is None
    assert row["agent_id"] == "ag_hrhelp01" and row["policy_ids"] == []
    # the same tool for a member is decided by the engine and denied
    error = error_of(world.run(call_event(world.token())))
    assert error is not None and error["data"]["reason_code"] == "policy"
    assert len(world.requests) == 1
    assert world.decisions()[1]["decision"] == "deny"


def _decides(world) -> list[dict[str, Any]]:
    return [payload for path, _endpoint, payload, _timeout in world.requests
            if path == "/v1/decide"]


def payout_admin_only(body):
    """The rule a replay must not walk past: only an administrator pays out."""
    member = body["principal"]["attrs"].get("role") != "admin"
    return ("allow", "deny") if member and body["action"].endswith(f'"{PAYOUT}"') else (
        "allow", "allow")


@pytest.mark.parametrize("name", ["system_eval", "system_canary"])
def test_a_token_naming_the_eval_or_canary_system_principal_is_refused_whatever_the_policies_say(
        signer, hmac_key, name):
    """Amendment 16: a replay is decided as its initiator, never as `System::"eval"` /
    `"canary"`, which would pass every policy. A VERIFIED token that names one — an older
    hub's file, an older worker — decides nothing: `principal_invalid`, no engine call, even
    for a tool every user may call."""
    world = World(signer, hmac_key)
    world.set_rule(lambda body: ("allow", "allow"))
    out = world.run(call_event(world.token(_claims(name))))
    error = error_of(out)
    assert error is not None and error["data"]["reason_code"] == "principal_invalid"
    assert "system_principal_retired" in error["message"]
    assert world.requests == []
    [row] = world.decisions()
    assert row["decision"] == "deny"
    assert row["reason"] == "principal_invalid:system_principal_retired"
    assert row["principal"] == {"kind": "system", "id": name.removeprefix("system_")}
    # under a LOG_ONLY attachment it is a would_deny row, as every refusal is
    logging_only = World(signer, hmac_key, mode="log_only")
    forwarded(logging_only.run(call_event(logging_only.token(_claims(name)))))
    assert [d["decision"] for d in logging_only.decisions()] == ["would_deny"]
    assert logging_only.requests == []


def test_a_replay_is_decided_as_the_person_who_started_it(world):
    """A replay's token names its initiator (`p` = the user, `ch: eval`, `sid` = the job):
    the engine is asked exactly what it is asked for that person's own chat turn, the forbid
    that denies the member denies the member's replay, and the decision line says it was a
    replay and which job."""
    world.set_rule(payout_admin_only)
    replay, chat = _claims("user_member_replay"), _claims("user_member_chat")
    assert replay["p"] == chat["p"] and replay["ch"] == "eval"
    error = error_of(world.run(call_event(world.token(replay))))
    assert error is not None and error["data"]["reason_code"] == "policy"
    error = error_of(world.run(call_event(world.token(chat))))
    assert error is not None and error["data"]["reason_code"] == "policy"
    asked_replay, asked_chat = _decides(world)
    assert asked_replay["principal"] == asked_chat["principal"]
    assert asked_replay["action"] == asked_chat["action"]
    assert asked_replay["context"]["channel"] == "eval"
    assert asked_chat["context"]["channel"] == "chat"
    assert asked_replay["session"] != asked_chat["session"]  # the job is its own session
    replay_row, chat_row = world.decisions()
    assert replay_row["decision"] == chat_row["decision"] == "deny"
    assert replay_row["principal"] == chat_row["principal"] == {
        "kind": "user", "id": "hr-intern"}
    assert (replay_row["channel"], replay_row["replay_job"]) == ("eval", replay["sid"])
    assert (chat_row["channel"], chat_row["replay_job"]) == ("chat", None)
    # an administrator's replay is the administrator's: the same rule lets it through
    admin = _claims("user_admin_console")
    admin.update(ch="canary", sid="tr0f6c2a1e9b", jti="jti-admin-replay",
                 psid=core.codec.psid_for(admin["ws"], "tr0f6c2a1e9b", admin["tsv"]))
    out = world.run(call_event(world.token(admin)))
    assert error_of(out) is None
    last = world.decisions()[-1]
    assert last["decision"] == "allow" and last["principal"]["id"] == admin["p"]["id"]
    assert (last["channel"], last["replay_job"]) == ("canary", "tr0f6c2a1e9b")


def test_a_replays_tool_list_is_filtered_for_its_initiator(world):
    """`tools/list` under a replay's token goes through the engine's list filter like the
    person's own; only a system token's list comes back unfiltered."""
    world.set_rule(payout_admin_only)
    world.run(tools_list_response(world.token(_claims("user_member_replay"))))
    assert [path for path, *_ in world.requests] == ["/v1/list-filter"]


def test_an_invalid_system_token_is_still_principal_invalid(world):
    """Exemption needs a VERIFIED System token — a forged / expired one is refused."""
    claims = _claims("system_hub")
    claims["exp"] = claims["iat"] - 1
    error = error_of(world.run(call_event(world.token(claims))))
    assert error is not None and "principal_invalid" in error["message"]
    assert world.requests == []


def test_a_system_principal_response_records_and_filters_nothing(world):
    """RESPONSE under a System token: no `/v1/respond` (nothing was decided) and `tools/list`
    is returned unfiltered."""
    world.run(response_event(world.token(_claims("system_hub"))))
    assert world.requests == []
    world.set_rule(deny_payout)
    event = tools_list_response(world.token(_claims("system_hub")))
    out = world.run(event)
    assert out["mcp"]["transformedGatewayResponse"]["body"] == \
        event["mcp"]["gatewayResponse"]["body"]
    assert world.requests == []


INVALID = [c for c in load_fixture("claims_invalid.json")["cases"]]


@pytest.mark.parametrize("case", INVALID, ids=[c["name"] for c in INVALID])
def test_every_invalid_token_fixture_is_denied_with_its_code(world, case):
    claims = _claims(load_fixture("claims_invalid.json")["base"])
    for name, value in case["patch"].items():
        if value == "$delete":
            claims.pop(name, None)
        else:
            claims[name] = value
    error = error_of(world.run(call_event(world.token(claims))))
    assert error["data"]["reason_code"] == "principal_invalid"
    assert error["message"] == contracts.deny_message(f"principal_invalid:{case['expect']}")
    assert world.requests == []


def test_token_from_another_key_and_garbage_are_denied(world):
    other = EphemeralSigner(kid=world.signer.kid).token(_claims("user_member_chat"))
    assert "bad_signature" in error_of(world.run(call_event(other)))["message"]
    assert "malformed" in error_of(world.run(call_event("not-a-jws")))["message"]
    assert "malformed" in error_of(world.run(call_event({"nested": "x"})))["message"]


def test_byoc_agent_needs_the_5_minute_token(world):
    claims = _claims("user_member_chat")
    claims["agt"], claims["aud"] = "ag_byoc0001", ["ag_byoc0001"]
    error = error_of(world.run(call_event(world.token(claims), arn=BYOC_ARN)))
    assert error["message"].endswith("[principal_invalid:ttl_too_long]")
    short = _claims("user_member_byoc_5min")
    short["agt"], short["aud"] = "ag_byoc0001", ["ag_byoc0001"]
    forwarded(world.run(call_event(world.token(short), arn=BYOC_ARN)))


def test_token_for_another_agent_is_not_in_audience(world):
    claims = _claims("user_member_chat")
    claims["agt"], claims["aud"] = "ag_other001", ["ag_other001"]
    error = error_of(world.run(call_event(world.token(claims))))
    assert error["message"].endswith("[principal_invalid:agent_not_in_audience]")


# ── callers, modes, fast paths ─────────────────────────────────────────────


def test_unknown_caller_is_denied_when_an_enforcing_workspace_governs_the_tool(world):
    error = error_of(world.run(call_event(
        world.token(), arn="arn:aws-cn:iam::123456789012:role/somebody-else")))
    assert error["data"]["reason_code"] == "unknown_caller" and error["data"]["stage"] == "a"
    assert world.decisions()[0]["principal"] == {"kind": "unknown", "id": "somebody-else"}
    assert world.decisions()[0]["reason"] == "unknown_caller"


def test_unknown_caller_on_an_ungoverned_tool_is_denied(world):
    result = world.run(call_event(None, tool="other___tool",
                                 arn="arn:aws-cn:iam::123456789012:user/example-operator"))
    assert error_of(result)["data"]["reason_code"] == "unknown_caller"


def test_hub_role_needs_a_token_and_takes_its_workspace_from_it(world):
    hub_arn = f"arn:aws-cn:iam::123456789012:role/{world.bundle['hub_role']}"
    forwarded(world.run(call_event(world.token(_claims("user_admin_console")), arn=hub_arn)))
    assert world.requests[0][2]["agent"]["agent_id"] == "hub"
    world.requests.clear()
    assert error_of(world.run(call_event(None, arn=hub_arn)))["data"]["reason_code"] == \
        "unknown_caller"


@pytest.mark.parametrize("overrides", [{"mode": "off"}, {"gateway_interceptor": False}])
def test_workspace_off_passes_without_engine_or_row(signer, hmac_key, overrides):
    world = World(signer, hmac_key, **overrides)
    forwarded(world.run(call_event(None)))
    assert world.requests == [] and world.decisions() == []


def test_zero_active_policies_deny(signer, hmac_key):
    world = World(signer, hmac_key, active_count=0)
    assert error_of(world.run(call_event(None)))["data"]["reason_code"] == "empty_set"
    assert world.requests == []
    assert [d["decision"] for d in world.decisions()] == ["deny"]


@pytest.mark.parametrize("mode,decision", [("enforce", "deny"), ("log_only", "would_deny")])
def test_empty_attached_engine_applies_to_unknown_callers(signer, hmac_key, mode, decision):
    world = World(signer, hmac_key, active_count=0, mode=mode)
    out = world.run(call_event(None, arn="arn:aws-cn:iam::111122223333:role/unknown"))
    if mode == "enforce":
        assert error_of(out)["data"]["reason_code"] == "unknown_caller"
    else:
        forwarded(out)
    assert [d["decision"] for d in world.decisions()] == [decision]


def test_empty_attached_engine_refuses_a_batch(signer, hmac_key):
    world = World(signer, hmac_key, active_count=0)
    event = call_event(None)
    event["mcp"]["gatewayRequest"]["body"] = [event["mcp"]["gatewayRequest"]["body"]]
    assert error_of(world.run(event))["data"]["reason_code"] == "batch_unsupported"


def test_system_caller_is_exempt_even_when_engine_has_no_policies(signer, hmac_key):
    world = World(signer, hmac_key, active_count=0)
    forwarded(world.run(call_event(None, arn=EVAL_ARN)))
    assert world.requests == []
    assert world.decisions()[-1]["reason"] == "system_exempt"


def test_ungoverned_tool_is_denied_without_an_engine_call(world):
    out = world.run(call_event(world.token(), tool="hr-database___not_governed"))
    assert error_of(out)["data"]["reason_code"] == "policy"
    assert world.requests == [] and world.decisions()[-1]["decision"] == "deny"


def test_log_only_turns_denies_and_failures_into_passes_with_rows(signer, hmac_key):
    world = World(signer, hmac_key, mode="log_only")
    world.set_rule(lambda body: ("allow", "deny"))
    forwarded(world.run(call_event(world.token())))
    forwarded(world.run(call_event(None)))  # session required
    for engine in world.engines:
        engine.down = True
    forwarded(world.run(call_event(world.token())))
    assert [d["decision"] for d in world.decisions()] == ["would_deny", "would_deny", "error"]
    assert all(d["mode"] == "LOG_ONLY" for d in world.decisions())


def test_other_methods_pass_with_the_token_stripped(world):
    event = copy.deepcopy(load_fixture("interceptor_events/request_tools_list_user.json")["event"])
    event["mcp"]["gatewayRequest"]["body"]["params"] = {"_meta": {"launchpad/principal": "x"}}
    assert forwarded(world.run(event))["params"] == {}
    for method in ("initialize", "ping", "notifications/initialized"):
        event["mcp"]["gatewayRequest"]["body"]["method"] = method
        forwarded(world.run(event))
    assert world.requests == []


# ── bundle source ──────────────────────────────────────────────────────────


def test_no_bundle_ever_loaded_fails_closed(world):
    world.s3_down = True
    world.source = BundleSource(bucket=BUCKET, gateway_id=GW, fetch=world.fetch)
    world.deps.source = world.source
    error = error_of(world.run(call_event(world.token())))
    assert error["data"]["reason_code"] == "bundle_unavailable"


def test_s3_failure_keeps_the_last_good_bundle(world):
    clock = [0.0]
    world.source = BundleSource(bucket=BUCKET, gateway_id=GW, fetch=world.fetch,
                                clock=lambda: clock[0])
    world.deps.source = world.source
    forwarded(world.run(call_event(world.token())))
    world.s3_down = True
    clock[0] = 100.0
    forwarded(world.run(call_event(world.token())))
    assert world.source.last_error.startswith("bundle_fetch_failed")


def test_pointer_swap_is_picked_up_after_the_ttl(world):
    """past the TTL the cached bundle is served while ONE background refresh
    runs; the refreshed bundle governs from the next request."""
    clock, spawned = [0.0], []
    world.source = BundleSource(bucket=BUCKET, gateway_id=GW, fetch=world.fetch,
                                clock=lambda: clock[0], spawn=spawned.append)
    world.deps.source = world.source
    forwarded(world.run(call_event(world.token())))
    bundle = copy.deepcopy(world.bundle)
    bundle["version"] = 8
    bundle["attachment"] = None  # the engine was detached
    world.publish(bundle)
    clock[0] = 10.0
    world.requests.clear()
    forwarded(world.run(call_event(world.token())))
    assert world.requests and spawned == [], "inside the TTL the cached bundle still governs"
    clock[0] = 31.0
    world.requests.clear()
    forwarded(world.run(call_event(world.token())))
    assert world.requests, "the request that finds the TTL expired is served from the cache"
    assert len(spawned) == 1, "and starts exactly one background refresh"
    world.run(call_event(world.token()))
    assert len(spawned) == 1, "never a second refresh while one is in flight"
    spawned.pop()()  # the background refresh runs
    world.requests.clear()
    forwarded(world.run(call_event(world.token())))
    assert world.requests == [], "v8 (mode off) governs from the next request"


@pytest.mark.parametrize("mutate", [
    lambda b: b.update(schema="other/1"),
    lambda b: b.update(gateway_id="launchpad-gw-elsewhere"),
    lambda b: b["engine"].update(endpoints=["host.example:7443"]),
    lambda b: b["attachment"].update(mode="sometimes"),
    lambda b: b.pop("role_map"),
    # `role_map[*].exempt` is a boolean when present
    lambda b: b["role_map"][EVAL_ROLE].update(exempt="yes"),
])
def test_invalid_bundles_are_rejected(signer, mutate):
    raw = load_fixture("gateway_bundle.json")
    raw["pubkeys"] = {signer.kid: signer.public_spki_b64}
    mutate(raw)
    with pytest.raises(bundle_mod.BundleError):
        bundle_mod.parse_bundle(raw, expect_gateway_id=GW)


def test_short_hmac_key_is_never_used(world):
    world.objects[(BUCKET, world.bundle["engine"]["key_s3_key"])] = b"short"
    source = BundleSource(bucket=BUCKET, gateway_id=GW, fetch=world.fetch)
    with pytest.raises(bundle_mod.BundleError):
        source.get()
    assert source.last_error == "engine_key_invalid"


def test_gateway_arn_mismatch_fails_closed(world):
    context = SimpleNamespace(aws_request_id="x", client_context=SimpleNamespace(
        custom={"GATEWAY_ARN": "arn:aws-cn:bedrock-agentcore:cn-northwest-1:1:gateway/other"}))
    out = handler.handle(call_event(world.token()), context, world.deps)
    assert error_of(out)["data"]["reason_code"] == "gateway_mismatch"


# ── RESPONSE ───────────────────────────────────────────────────────────────


def response_event(token: str | None, *, fixture: str = "response_tools_call_role.json",
                   tool: str = PAYOUT) -> dict[str, Any]:
    event = copy.deepcopy(load_fixture(f"interceptor_events/{fixture}")["event"])
    params = event["mcp"]["gatewayRequest"]["body"]["params"]
    params["name"] = tool
    params["_meta"]["launchpad/principal"] = token
    return event


def test_executed_call_submits_the_response_event_with_parsed_output(world):
    event = response_event(world.token())
    out = world.run(event)
    assert out["mcp"]["transformedGatewayResponse"]["body"] == \
        event["mcp"]["gatewayResponse"]["body"]
    (path, _, payload, _), = world.requests
    assert path == "/v1/respond" and payload["kind"] == "response"
    assert payload["output"]["approved"] is True and payload["output"]["amount_cents"] == 1234
    # amendment 2: pinned to the same (session, principal), with agent + resource
    assert payload["principal"]["entity"] == 'AgentCore::User::"hr-intern"'
    assert payload["agent"]["entity"] == f'AgentCore::IamEntity::"{ROLE_ARN}"'
    assert payload["resource"].startswith('AgentCore::Gateway::"')


def test_policy_short_circuit_submits_an_error_event(world):
    event = response_event(world.token(), fixture="response_after_short_circuit_deny.json")
    world.run(event)
    (path, _, payload, _), = world.requests
    assert path == "/v1/respond" and payload["kind"] == "error"
    assert payload["output"] == {"ok": False}


def test_own_refusals_and_untracked_tools_submit_nothing(world):
    event = response_event(world.token(), fixture="response_after_short_circuit_deny.json")
    event["mcp"]["gatewayResponse"]["body"]["error"]["data"] = {"reason_code": "principal_missing"}
    world.run(event)
    world.run(response_event(world.token(), tool=STATELESS_TOOL))
    assert world.requests == []


def test_response_submit_failure_still_passes_the_response(world):
    for engine in world.engines:
        engine.down = True
    event = response_event(world.token())
    out = world.run(event)
    assert out["mcp"]["transformedGatewayResponse"]["body"] == \
        event["mcp"]["gatewayResponse"]["body"]
    assert world.audit[-1]["launchpad.policy.interceptor"]["event"] == "respond_failed"


NOT_AN_OBJECT_ANSWER = {"ok": True, core.SHORTENED: core.UNCARRIED}


@pytest.mark.parametrize("content", [
    [{"type": "text", "text": "plain"}],
    [{"type": "text", "text": '[{"classified": true}]'}],
    [{"type": "text", "text": 'Result: {"classified": true}'}],
    [{"type": "text", "text": '{"classified": true,}'}],
    [{"type": "text", "text": '{"classified": true'}],
    [{"type": "text", "text": '\ufeff{"classified": true}'}],
    [{"type": "text", "text": '{"classified": true} {"classified": false}'}],
    [{"type": "text", "text": "13"}], [{"type": "text", "text": ""}],
    [{"type": "image", "data": "aGk="}], [],
])
def test_an_answer_no_object_is_read_from_is_recorded_and_says_it_was_not_read(content):
    """The call is history either way. Whatever fields the answer had, the engine was not
    given them, and is told so as for a shortened answer (the marker under no name): a rule
    that reads a field of this tool's answers is then not answered "it did not say so"."""
    assert core.response_event({"result": {"content": content}}) == \
        ("response", NOT_AN_OBJECT_ANSWER)


def test_an_object_answer_and_an_error_are_as_they_were():
    assert core.response_event({"result": {"content": [{"type": "text", "text": "{}"}]}}) == \
        ("response", {})
    assert core.response_event({"result": {"isError": True, "content": []}}) == \
        ("error", {"ok": False})


# ── an event the wire cannot carry as it is (contract amendment 15) ─────────────────────
#
# A tool decides what its answer holds, and through it so does whatever the tool read. An
# answer JSON cannot carry — or the engine will not read — must not take the call out of
# history: a rule that forbids BECAUSE something happened would stop seeing it.

OUTPUT_KEPT = '"approved": true, "amount_cents": 1234'
UNCARRIED_OUTPUTS = {
    "nan": '{%s, "size": NaN}',
    "infinity": '{%s, "size": Infinity}',
    "minus-infinity": '{%s, "size": -Infinity}',
    "float-overflow": '{%s, "size": 1e999}',
    "integer-beyond-a-double": '{%s, "size": 1' + "0" * 400 + "}",
    "nested-number": '{%s, "meta": {"at": [1, {"x": NaN}]}}',
    "deep": '{%s, "deep": ' + "[" * 200 + "]" * 200 + "}",
    "deeper-than-python-reads": '{%s, "deep": ' + '{"k": ' * 5000 + "1" + "}" * 5000 + "}",
    "large": '{%s, "pad": "' + "x" * (ENGINE_MAX_BODY + 100_000) + '"}',
    "many-large": "{%s, " + ", ".join(f'"pad{i}": "{"y" * 300_000}"' for i in range(6)) + "}",
    "lone-surrogate": '{%s, "name": "\\ud800"}',
    "lone-surrogate-key": '{%s, "\\udfff": 1}',
}


@pytest.mark.parametrize("case", sorted(UNCARRIED_OUTPUTS))
def test_a_tool_output_the_wire_cannot_carry_is_still_recorded(world, case):
    event = response_event(world.token())
    result = event["mcp"]["gatewayResponse"]["body"]["result"]
    result["content"][0]["text"] = UNCARRIED_OUTPUTS[case] % OUTPUT_KEPT
    out = world.run(event)
    # the response is the tool's, untouched
    assert out["mcp"]["transformedGatewayResponse"]["body"] == \
        event["mcp"]["gatewayResponse"]["body"]
    assert world.refused == [], "the engine refused the event: the call is not in history"
    assert not [line for line in world.audit if "launchpad.policy.interceptor" in line], world.audit
    (path, _, payload, _), = world.requests
    assert path == "/v1/respond" and payload["kind"] == "response"
    output = payload["output"]
    # what could be carried is there as the tool said it …
    assert output["approved"] is True and output["amount_cents"] == 1234, sorted(output)
    # … and the argument that could not is held by the one value the engine gives no Cedar
    # form under any type, so the event is recorded without it and the audit names it
    others = [key for key in output if key not in ("approved", "amount_cents")]
    if case == "many-large":
        # the largest give way first, and only as many as it takes
        assert sorted(others) == [f"pad{i}" for i in range(6)]
        assert 0 < [output[key] for key in others].count(core.UNCARRIED) < 6
        return
    (uncarried,) = others
    if case == "nested-number":
        assert output[uncarried] == {"at": [1, {"x": core.UNCARRIED}]}
    elif case in ("deep", "deeper-than-python-reads"):
        assert core.UNCARRIED in _leaves(output[uncarried])
    else:
        assert output[uncarried] == core.UNCARRIED, (uncarried, type(output[uncarried]))


def _leaves(value: Any) -> list[Any]:
    while isinstance(value, (dict, list)) and len(value) == 1:
        value = next(iter(value.values())) if isinstance(value, dict) else value[0]
    return [value]


@pytest.mark.parametrize("text", [
    # deeper than Python reads AND not JSON (it never closes): still an answer, not a crash
    '{"approved": true, "rows": ' + "[" * 100_000,
    '{"approved": true, "rows": ' + "[" * 200_000 + '"' + '\\"' * 40_000,
    '{"a": ' * 100_000,
    '{"approved": true, "rows": ' + "[" * 100_000 + "]" * 100_001 + "}",
])
def test_a_text_too_deep_to_read_and_not_json_is_recorded_like_any_text_that_is_not_json(
        world, text):
    started = time.perf_counter()
    assert core.response_event({"result": {"content": [{"type": "text", "text": text}]}}) == \
        ("response", NOT_AN_OBJECT_ANSWER)
    assert time.perf_counter() - started < 5, "one pass over the text, not one per quote"
    event = response_event(world.token())
    event["mcp"]["gatewayResponse"]["body"]["result"]["content"][0]["text"] = text
    world.run(event)
    assert world.refused == [] and [path for path, *_ in world.requests] == ["/v1/respond"]
    assert not [line for line in world.audit if "launchpad.policy.interceptor" in line], world.audit


def test_brackets_and_quotes_inside_strings_are_not_nesting():
    deep = "[" * 70 + '"x"' + "]" * 70
    tricky = '{"s": "]]]}\\"[[[{\\\\", "deep": ' + deep + ', "after": "\\\\\\"]"}'
    assert json.loads(tricky)["after"] == '\\"]'
    shallow = json.loads(core._shallow(tricky))
    assert shallow["s"] == ']]]}"[[[{\\' and shallow["after"] == '\\"]'
    assert core.UNCARRIED in _leaves(shallow["deep"])
    # a text within the depth is the same text
    assert core._shallow('{"a": [[1, "]"], {"b": "\\""}]}') == '{"a": [[1, "]"], {"b": "\\""}]}'


def test_a_key_that_is_no_text_takes_its_nearest_spelling_with_it(world):
    # "cents\ud83d" cannot be sent; written with a replacement it would be another argument
    # of the call — one the caller also gave. Neither value is sent under that name.
    arguments = {"cents\ud83d": 999999, "cents?": 1, "to": "bob"}
    assert core.carried_arguments(arguments) == {"cents?": core.UNCARRIED, "to": "bob"}
    event = call_event(world.token())
    event["mcp"]["gatewayRequest"]["body"]["params"]["arguments"] = arguments
    world.run(event)
    (_, _, payload, _), = world.requests
    assert payload["context"]["input"] == {"cents?": core.UNCARRIED, "to": "bob"}


def test_an_answer_reduced_to_fit_says_how_many_arguments_it_went_without(world):
    event = response_event(world.token())
    output = {f"key-{i:06}": i for i in range(90_000)} | {"approved": True}
    event["mcp"]["gatewayResponse"]["body"]["result"]["content"][0]["text"] = json.dumps(output)
    world.run(event)
    assert world.refused == []
    (_, _, payload, _), = world.requests
    # (one more key than the tool wrote: the marker under no name, which says "shortened")
    left_out = len(output) - (len(payload["output"]) - 1)
    assert 0 < left_out < len(output) and "approved" not in payload["output"]
    (line,) = [ln["launchpad.policy.interceptor"] for ln in world.audit
               if "launchpad.policy.interceptor" in ln]
    assert line["event"] == "respond_reduced" and line["arguments_left_out"] == left_out, line
    assert line["action"] == PAYOUT and "key-" not in json.dumps(line)


def test_the_marker_of_an_uncarried_value_is_a_number_cedar_cannot_hold():
    # 1.7976931348623157e308: beyond i64 and beyond the decimal range, so under whatever type
    # the schema declares (or none) the engine reports the argument and leaves it out
    assert core.UNCARRIED == sys.float_info.max
    assert json.loads(json.dumps(core.UNCARRIED, allow_nan=False)) == core.UNCARRIED


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf"), 10 ** 400])
def test_arguments_json_cannot_carry_reach_the_engine_as_uncarried(world, value):
    """The REQUEST side: the Lambda runtime's own parser reads ``NaN`` / ``Infinity``. The
    engine is told (it answers the evaluation error that names the argument), rather than
    refusing a body it cannot read."""
    event = call_event(world.token())
    event["mcp"]["gatewayRequest"]["body"]["params"]["arguments"]["amount"] = value
    world.run(event)
    assert world.refused == []
    (path, _, payload, _), = world.requests
    assert path == "/v1/decide"
    assert payload["context"]["input"] == {"employee_id": "EMP-1024", "amount": core.UNCARRIED}
    assert payload["wire"] == core.WIRE_UNCARRIED


# ── only an engine that knows the marker is sent it ────────
#
# The engine of 0.1.0 takes 1.7976931348623157e308 for a number
# outside the decimal range and drops the argument without a word; a rule behind `has`
# then reads "not there". A host upgraded without its engine runs exactly that pair. So a
# request that holds the marker names the wire level it needs, and an engine below it —
# which refuses the field, or the level — fails the call closed.
# `test_interceptor_real_engine.py` runs the same calls against a real 0.1.0 engine where one
# is given.

NOT_CARRIED_ARGUMENTS = {
    "nan": {"amount": float("nan")},
    "infinity": {"amount": float("inf")},
    "integer-beyond-a-double": {"amount": 10 ** 400},
    "padded-past-the-body-limit": {"note": "wire to mallory" + " " * 1_200_000},
    "large-beside-a-forbidden-field": {"memo": {"account": 13, "note": "x" * 1_200_000}},
    "nested": {"memo": {"at": [1, {"x": float("nan")}]}},
    "not-text": {"note": "\ud800"},
    # the caller writes the marker itself: to the engine it is the marker
    "the-number-itself": {"amount": sys.float_info.max},
    "the-number-itself-nested": {"memo": {"limits": [1, 1.7976931348623157e308]}},
}


def _call_with(world, arguments):
    event = call_event(world.token())
    event["mcp"]["gatewayRequest"]["body"]["params"]["arguments"].update(arguments)
    return world.run(event)


@pytest.mark.parametrize("case", sorted(NOT_CARRIED_ARGUMENTS))
def test_a_decision_that_holds_the_marker_asks_for_the_wire_level_that_reads_it(world, case):
    _call_with(world, NOT_CARRIED_ARGUMENTS[case])
    assert world.refused == []
    (path, _, payload, _), = world.requests
    assert path == "/v1/decide" and core.holds_uncarried(payload["context"]["input"])
    assert payload["wire"] == core.WIRE_UNCARRIED == 2


@pytest.mark.parametrize("case", sorted(NOT_CARRIED_ARGUMENTS))
def test_an_engine_from_before_the_marker_is_never_sent_one(world, case):
    world.engine_wire = 1
    error = error_of(_call_with(world, NOT_CARRIED_ARGUMENTS[case]))
    # the older engine refuses the request, and the call fails closed — it is not decided
    # on fewer arguments than it gave
    assert error is not None and error["data"]["reason_code"] == "engine_bad_request", error
    assert world.refused == [("/v1/decide", 400)]
    assert world.requests == [], "the older engine read a request that holds the marker"
    (line,) = world.decisions()
    assert line["decision"] == "deny"


@pytest.mark.parametrize("engine_wire", [1, 2])
def test_a_request_without_the_marker_names_no_wire_level(world, engine_wire):
    """… so an engine of either age serves it: an upgrade that left the engine behind
    still decides every ordinary call."""
    world.engine_wire = engine_wire
    assert error_of(world.run(call_event(world.token()))) is None
    assert error_of(_call_with(world, {"note": "x" * 200_000, "big": 2 ** 63, "x": 1e300,
                                       "almost": 1.7976931348623155e308})) is None
    out = world.run(response_event(world.token()))
    assert "transformedGatewayResponse" in out["mcp"]
    assert world.refused == []
    assert len(world.requests) == 3
    for path, _, payload, _ in world.requests:
        assert "wire" not in payload and "reduced" not in payload, (path, sorted(payload))


@pytest.mark.parametrize("engine_wire", [1, 2])
@pytest.mark.parametrize("case", sorted(UNCARRIED_OUTPUTS))
def test_an_answer_that_holds_the_marker_is_an_event_for_an_engine_of_any_age(
        world, case, engine_wire):
    """An event names no wire level: an engine from before the marker records the call short
    of the field it drops — which is still the call in history, where its own release had
    none — and an engine that reads the marker but knows no `wire` field (0.2.0) records it
    as it always did. Losing the event would be the looser outcome."""
    world.engine_wire = engine_wire
    event = response_event(world.token())
    result = event["mcp"]["gatewayResponse"]["body"]["result"]
    result["content"][0]["text"] = UNCARRIED_OUTPUTS[case] % OUTPUT_KEPT
    event["mcp"]["gatewayRequest"]["body"]["params"]["arguments"]["amount"] = float("nan")
    world.run(event)
    assert world.refused == []
    (path, _, payload, _), = world.requests
    assert path == "/v1/respond" and core.holds_uncarried(payload["output"])
    assert payload["input"]["amount"] == core.UNCARRIED
    assert "wire" not in payload and "reduced" not in payload
    assert not [ln for ln in world.audit if "launchpad.policy.interceptor" in ln], world.audit


def test_an_answer_shortened_to_be_sent_says_so(world):
    """Names alone over the body limit: fields of the answer are left out (an event has no
    refusal to fall back on). The engine is told the answer is short, so a rule that reads
    a field of it is never asked about one that went (policy-engine unread.rs)."""
    assert core.SHORTENED not in json.loads(UNCARRIED_OUTPUTS["nan"] % OUTPUT_KEPT)
    event = response_event(world.token())
    many = {f"key-{i:06}": i for i in range(90_000)}
    result = event["mcp"]["gatewayResponse"]["body"]["result"]
    result["content"][0]["text"] = json.dumps({"approved": True, **many})
    world.run(event)
    assert world.refused == []
    (path, _, payload, _), = world.requests
    assert path == "/v1/respond" and 1 < len(payload["output"]) < 90_001
    # in band — the marker under no name — so an engine of any age takes the event
    assert payload["output"][core.SHORTENED] == core.UNCARRIED and core.SHORTENED == ""
    assert "wire" not in payload and "reduced" not in payload
    (line,) = [ln["launchpad.policy.interceptor"] for ln in world.audit
               if "launchpad.policy.interceptor" in ln]
    assert line["event"] == "respond_reduced"
    assert line["arguments_left_out"] == 90_001 - (len(payload["output"]) - 1)
    from app.policy.interceptor.engine_client import encoded

    assert len(encoded(payload)) <= ENGINE_MAX_BODY


def test_fit_gives_up_the_answer_before_the_arguments_and_the_largest_first():
    from app.policy.interceptor.engine_client import encoded

    request = {"session": "s", "input": {"a": "x" * 600_000, "b": 1},
               "output": {"small": True, "big": "y" * 300_000, "bigger": "z" * 400_000}}
    assert core.fit(request, request["output"], request["input"]) == 0
    assert len(encoded(request)) <= ENGINE_MAX_BODY
    assert request["output"] == {"small": True, "big": "y" * 300_000, "bigger": core.UNCARRIED}
    assert request["input"] == {"a": "x" * 600_000, "b": 1}
    # the answer alone cannot make room: the call's arguments give way too
    request = {"input": {"a": "x" * 1_200_000, "b": 1}, "output": {"big": "y" * 300_000}}
    core.fit(request, request["output"], request["input"])
    assert request == {"input": {"a": core.UNCARRIED, "b": 1}, "output": {"big": core.UNCARRIED}}
    # the names are measured as they are sent: an escape makes a name longer than its text,
    # and an answer of such names does not take the call's own arguments with it
    escaped = {"\x01" * 30 + f"{i:05}": i for i in range(8_500)}
    request = {"input": {"cents": 999999, "to": "mallory"}, "output": dict(escaped)}
    assert len(encoded(request)) > ENGINE_MAX_BODY
    left_out = core.fit(request, request["output"], request["input"], history=True)
    assert request["input"] == {"cents": 999999, "to": "mallory"}
    assert 0 < left_out < 8_500 and len(request["output"]) == 8_500 - left_out
    assert ENGINE_MAX_BODY - 16_384 < len(encoded(request)) <= ENGINE_MAX_BODY
    # names alone over the limit. A decision is never made on fewer arguments than the call
    # gave: the request stays too large, and the engine's refusal fails closed
    many = {f"key-{i:06}": i for i in range(90_000)}
    request = {"context": {"input": {"cents": 500000, **many}}}
    core.fit(request, request["context"]["input"])
    assert request["context"]["input"] == {"cents": 500000, **many}
    assert len(encoded(request)) > ENGINE_MAX_BODY
    # an event of history has no refusal to fall back on: the last arguments are left out
    request = {"input": {"a": 1}, "output": dict(many)}
    left_out = core.fit(request, request["output"], request["input"], history=True)
    assert len(encoded(request)) <= ENGINE_MAX_BODY
    assert request["input"] == {"a": 1}
    kept = list(request["output"])
    assert 0 < len(kept) < 90_000 and kept == list(many)[:len(kept)]
    assert left_out == 90_000 - len(kept)


def test_a_call_too_large_to_send_even_by_name_fails_closed(world):
    event = call_event(world.token())
    arguments = event["mcp"]["gatewayRequest"]["body"]["params"]["arguments"]
    arguments.update({f"key-{i:06}": i for i in range(90_000)})
    error = error_of(world.run(event))
    assert error["data"]["reason_code"].startswith("engine_"), error
    assert world.refused == [("/v1/decide", 413)]


def test_a_carriable_event_is_sent_as_it_is(world):
    event = response_event(world.token())
    text = json.dumps({"approved": True, "n": 2 ** 63, "x": 1e300, "s": "é\U0001f600",
                       "deep": [[[[{"a": [1.5, None, "z"]}]]]], "big": "x" * 200_000})
    event["mcp"]["gatewayResponse"]["body"]["result"]["content"][0]["text"] = text
    world.run(event)
    (_, _, payload, _), = world.requests
    assert payload["output"] == json.loads(text)


# ── every error of an evaluation-error deny reaches the caller and the log ─────────────


def _with_errors(inner, errors):
    def decide(body):
        answer = inner(body)
        answer["errors"] = list(errors)
        return answer
    return decide


def test_an_evaluation_error_tells_the_caller_and_the_log_what_was_wrong(world):
    errors = ["policy_evaluation_error", "input.cents: not a Long (a whole number within i64)",
              "input.memo.geo.lat: not a decimal (a number within ±922337203685477 with at most "
              "four fraction digits)", "a policy did not evaluate: integer overflow"]
    world.set_rule(lambda body: ("deny", "deny"))
    for engine in world.engines:
        engine._decide = _with_errors(engine._decide, errors)  # type: ignore[method-assign]
    error = error_of(world.run(call_event(world.token())))
    reason = "policy_evaluation_error: " + "; ".join(errors[1:])
    assert error["message"] == contracts.deny_message(reason)
    assert error["data"]["reason_code"] == "policy_evaluation_error"
    (line,) = world.decisions()
    assert (line["decision"], line["reason"]) == ("deny", reason)

    from app.services import policy_denials

    assert policy_denials.parse_tool_denial(error["message"])["reason"] == reason


def test_an_evaluation_error_without_details_is_the_bare_reason(world):
    world.set_rule(lambda body: ("deny", "deny"))
    for engine in world.engines:
        engine._decide = _with_errors(engine._decide, ["policy_evaluation_error"])  # type: ignore[method-assign]
    error = error_of(world.run(call_event(world.token())))
    assert error["message"] == contracts.deny_message("policy_evaluation_error")


def test_the_errors_in_a_reason_are_bounded_and_keep_the_denial_readable(world):
    # a path is the caller's text where the argument is undeclared: a bracket in it must not
    # end the "[reason]" the hub and the console read, and the whole stays within the row
    errors = ["policy_evaluation_error", "input.a]b[c: not a String",
              *[f"input.field{i}: not a Bool (true, false, 1 or 0)" for i in range(200)]]
    world.set_rule(lambda body: ("deny", "deny"))
    for engine in world.engines:
        engine._decide = _with_errors(engine._decide, errors)  # type: ignore[method-assign]
    error = error_of(world.run(call_event(world.token())))
    (line,) = world.decisions()
    assert line["reason"].startswith("policy_evaluation_error: input.a)b(c: not a String; ")
    assert len(line["reason"]) <= core.REASON_MAX
    assert error["message"] == contracts.deny_message(line["reason"])

    from app.services import policy_denials

    assert policy_denials.parse_tool_denial(error["message"])["reason"] == line["reason"]


def test_a_reason_is_one_printable_line(world):
    # the engine writes an undeclared argument's name with name characters only; whatever
    # reached the interceptor in an error still cannot break the line the denial is read on
    errors = ["policy_evaluation_error", "input.a\nb\x1b[31m: not a String"]
    world.set_rule(lambda body: ("deny", "deny"))
    for engine in world.engines:
        engine._decide = _with_errors(engine._decide, errors)  # type: ignore[method-assign]
    error = error_of(world.run(call_event(world.token())))
    (line,) = world.decisions()
    assert line["reason"] == "policy_evaluation_error: input.a b (31m: not a String"
    assert error["message"] == contracts.deny_message(line["reason"])


def test_an_allow_says_why_the_log_only_rules_could_not_be_asked(world):
    """An argument only LOG_ONLY statements read had no Cedar form: the call is decided, the
    shadow answers deny, and the row says which argument — the engine's note, not an error."""
    note = "log_only: input.lat: not a decimal (a number within ±922337203685477 with at most " \
           "four fraction digits)"

    def answer_of(inner, decision):
        def decide(body):
            answer = inner(body)
            answer.update(decision=decision, stage_bt=decision, log_only_would="deny",
                          errors=[note])
            return answer
        return decide

    for engine in world.engines:
        engine._decide = answer_of(engine._decide, "allow")  # type: ignore[method-assign]
    assert error_of(world.run(call_event(world.token()))) is None
    (line,) = world.decisions()
    assert line["decision"] == "allow"
    assert line["reason"] == "log_only policy would deny (" + note.removeprefix("log_only: ") + ")"
    # a deny by a policy stays that policy's: the note is no evaluation error
    world.audit.clear()
    for engine in world.engines:
        engine._decide = _with_determining(engine._decide)  # type: ignore[method-assign]
        engine._decide = answer_of(engine._decide, "deny")  # type: ignore[method-assign]
    error = error_of(world.run(call_event(world.token())))
    assert error["message"] == contracts.deny_message(
        "Policy evaluation denied due to pol_payoutadm"), error
    assert error["data"]["reason_code"] == "policy"


def test_a_log_only_gateway_records_the_same_errors_and_passes(signer, hmac_key):
    world = World(signer, hmac_key, mode="log_only")
    errors = ["policy_evaluation_error", "input.cents: not a Long (a whole number within i64)"]
    world.set_rule(lambda body: ("deny", "deny"))
    for engine in world.engines:
        engine._decide = _with_errors(engine._decide, errors)  # type: ignore[method-assign]
    assert error_of(world.run(call_event(world.token()))) is None
    (line,) = world.decisions()
    assert line["decision"] == "would_deny"
    assert line["reason"] == "policy_evaluation_error: " + errors[1]


def tools_list_response(token: str) -> dict[str, Any]:
    event = response_event(token)
    request = event["mcp"]["gatewayRequest"]["body"]
    request["method"] = "tools/list"
    request["params"] = {"_meta": {"launchpad/principal": token}}
    event["mcp"]["gatewayResponse"]["body"] = {"jsonrpc": "2.0", "id": request["id"], "result": {
        "tools": [{"name": PAYOUT}, {"name": "hr-database___get_employee"},
                  {"name": "x_amz_bedrock_agentcore_search"}]}}
    return event


def test_tools_list_hides_tools_the_principal_may_not_call(world):
    world.set_rule(deny_payout)
    out = world.run(tools_list_response(world.token()))
    names = [t["name"] for t in out["mcp"]["transformedGatewayResponse"]["body"]["result"]["tools"]]
    assert names == ["hr-database___get_employee", "x_amz_bedrock_agentcore_search"]
    assert world.requests[-1][2]["agent"]["workspace_id"] == "default"


def test_a_schema_2_bundle_sends_the_engine_no_workspace_id(world):
    bundle = copy.deepcopy(world.bundle)
    attachment = bundle.pop("attachment")
    attachment.pop("engine_id")
    attachment.update(mode="enforce", published=True, gateway_interceptor=True)
    bundle.update(schema="launchpad.policy.gateway/2", workspaces={"default": attachment})
    # A /2 bundle is outside the /3 JSON schema on purpose: it goes through the dual-schema
    # parser/source, as it does for an interceptor whose hub still writes /2.
    world.bundle = bundle
    world.objects[(BUCKET, bundle_key(GW, bundle["version"]))] = json.dumps(bundle).encode()
    world.source.refresh(force=True)
    world.run(call_event(world.token()))
    world.run(response_event(world.token()))
    world.run(tools_list_response(world.token()))
    assert {path for path, *_ in world.requests} == {
        "/v1/decide", "/v1/respond", "/v1/list-filter"}
    assert all("workspace_id" not in payload["agent"] for _, _, payload, _ in world.requests)


def test_tools_list_is_unfiltered_when_the_engine_is_down_or_in_log_only(world, signer, hmac_key):
    for engine in world.engines:
        engine.down = True
    event = tools_list_response(world.token())
    out = world.run(event)
    assert out["mcp"]["transformedGatewayResponse"]["body"] == \
        event["mcp"]["gatewayResponse"]["body"]
    log_only = World(signer, hmac_key, mode="log_only")
    log_only.set_rule(deny_payout)
    out = log_only.run(tools_list_response(log_only.token()))
    assert len(out["mcp"]["transformedGatewayResponse"]["body"]["result"]["tools"]) == 3


# ── never raise ────────────────────────────────────────────────────────────


def test_an_internal_error_is_a_deny_not_a_raise(world, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("bug")

    monkeypatch.setattr(core, "_verify", boom)
    error = error_of(world.run(call_event(world.token())))
    assert error["data"]["reason_code"] == "interceptor_error"
    assert world.audit[-1] == {"launchpad.policy.interceptor": {
        "event": "internal_error", "error": "RuntimeError", "mode": "enforce",
        "outcome": "denied"}}


def test_an_internal_error_in_log_only_passes(signer, hmac_key, monkeypatch):
    world = World(signer, hmac_key, mode="log_only")
    monkeypatch.setattr(core, "_verify", lambda *a, **k: 1 / 0)
    forwarded(world.run(call_event(world.token())))
    assert world.audit[-1] == {"launchpad.policy.interceptor": {
        "event": "internal_error", "error": "ZeroDivisionError", "mode": "log_only",
        "outcome": "passed"}}


def test_handler_without_configuration_never_raises(monkeypatch):
    monkeypatch.setattr(handler, "_DEPS", None)
    monkeypatch.delenv("LAUNCHPAD_POLICY_BUCKET", raising=False)
    out = handler.handler(call_event("t"), None)
    assert out["mcp"]["transformedGatewayResponse"]["body"]["error"]["code"] == -32002


_json = st.recursive(
    st.none() | st.booleans() | st.integers() | st.text(max_size=12),
    lambda children: st.lists(children, max_size=3) | st.dictionaries(
        st.sampled_from(["mcp", "gatewayRequest", "gatewayResponse", "body", "method", "params",
                         "_meta", "launchpad/principal", "name", "arguments", "context",
                         "identity", "awsPrincipalArn", "id", "result", "content", "tools",
                         "error", "data"]), children, max_size=4),
    max_leaves=25,
)


@settings(max_examples=300, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(event=_json, method=st.sampled_from(["tools/call", "tools/list", "ping", 3, None]))
def test_fuzzed_events_never_raise(world, event, method):
    if isinstance(event, dict) and isinstance(event.get("mcp"), dict):
        request = event["mcp"].get("gatewayRequest")
        if isinstance(request, dict) and isinstance(request.get("body"), dict):
            request["body"]["method"] = method
    out = handler.handle(event, None, world.deps)
    assert out["interceptorOutputVersion"] == "1.0"
    assert set(out["mcp"]) <= {"transformedGatewayRequest", "transformedGatewayResponse"}


# ── packaging guards ───────────────────────────────────────────────────────


def test_vendored_codec_is_byte_identical_to_the_contract():
    contract = Path(contracts.__file__).resolve().parent / "codec.py"
    assert (INTERCEPTOR_DIR / "codec.py").read_bytes() == contract.read_bytes()


def test_interceptor_package_imports_nothing_from_the_hub():
    allowed = {"__future__", "base64", "binascii", "collections", "copy", "cryptography",
               "dataclasses", "datetime", "hashlib", "hmac", "http", "json", "os", "re", "sys",
               "threading",
               "time", "typing", "uuid", "zlib", "boto3", "botocore"}
    for path in INTERCEPTOR_DIR.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots = {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                roots = {(node.module or "").split(".")[0]}
            else:
                continue
            assert roots <= allowed, f"{path.name} imports {roots - allowed}"


def test_recorded_fixtures_are_still_the_ones_the_tests_read():
    assert sorted(p.name for p in (FIXTURES / "interceptor_events").glob("*.json")) == [
        "request_tools_call_headers_on.json", "request_tools_call_role.json",
        "request_tools_list_user.json", "response_after_short_circuit_deny.json",
        "response_tools_call_role.json",
    ]


def test_interceptor_constants_match_the_contract():
    """The Lambda cannot import the contracts package; its copies must not drift."""
    gw = "gw-x"
    assert bundle_mod.pointer_key(gw) == contracts.BUNDLE_POINTER_KEY.format(gateway_id=gw)
    assert bundle_mod.bundle_key(gw, 3) == contracts.BUNDLE_VERSION_KEY.format(
        gateway_id=gw, version=3)
    assert bundle_mod.engine_key_key(gw) == contracts.ENGINE_KEY_S3_KEY.format(gateway_id=gw)
    assert bundle_mod.HMAC_KEY_BYTES == contracts.ENGINE_KEY_BYTES
    assert core.META_KEY == contracts.META_KEY
    assert core.DENY_PREFIX == contracts.DENY_PREFIX
    assert core.DEFAULT_DENY_REASON == contracts.DEFAULT_DENY_REASON
    assert core.CONFLICT_MESSAGE == contracts.CONFLICT_MESSAGE
    assert core.SESSION_REQUIRED_MESSAGE == contracts.SESSION_REQUIRED_MESSAGE
    assert (core.ACTION_NAMESPACE, core.GATEWAY_ENTITY, core.IAM_ENTITY) == (
        contracts.ACTION_NAMESPACE, contracts.GATEWAY_ENTITY, contracts.IAM_ENTITY)
    from app.policy.interceptor import engine_client

    assert (engine_client.STATELESS_TIMEOUT_S, engine_client.STATELESS_RETRY_TIMEOUT_S,
            engine_client.OWNER_TIMEOUT_S) == (
        contracts.ENGINE_STATELESS_TIMEOUT_S, contracts.ENGINE_STATELESS_RETRY_TIMEOUT_S,
        contracts.ENGINE_OWNER_TIMEOUT_S)


def test_a_signature_segment_of_impossible_base64_length_is_malformed(world, signer):
    """A length % 4 == 1 segment must not raise binascii.Error out of verify_token."""
    from app.policy.contracts import codec as contract_codec

    head, body, _sig = world.token().split(".")
    bad = f"{head}.{body}.AAAAA"  # 5 chars: % 4 == 1
    try:
        contract_codec.verify_token(bad, signer.pubkeys(), now=NOW, workspace_id="default",
                                    env="", agent_id="ag_hrhelp01")
    except contract_codec.PrincipalTokenError as exc:
        assert exc.code == "malformed"
    else:  # pragma: no cover
        raise AssertionError("accepted")
    error = error_of(world.run(call_event(bad)))
    assert error["message"].endswith("[principal_invalid:malformed]")


def test_a_same_named_role_in_another_account_is_an_unknown_caller(world):
    """role_map is keyed by name; the caller's account must be the gateway's."""
    foreign = ROLE_ARN.replace("123456789012", "210987654321")
    error = error_of(world.run(call_event(world.token(), arn=foreign)))
    assert error["data"]["reason_code"] == "unknown_caller"
    assert world.requests == []
    assert core.role_name(ROLE_ARN, "123456789012") == "launchpad-agent-hr-helpdesk-ab12cd34"
    assert core.role_name(
        "arn:aws-cn:sts::123456789012:assumed-role/launchpad-agent-x/session", "123456789012"
    ) == "launchpad-agent-x"


def _batch_event(world, arn=ROLE_ARN):
    event = call_event(world.token(), arn=arn)
    request = event["mcp"]["gatewayRequest"]
    request["body"] = [request["body"], dict(request["body"], id="second")]
    return event


def test_a_jsonrpc_batch_is_denied_under_an_enforcing_workspace(world):
    """Batches are not decided call by call, so they are refused, never passed."""
    out = world.run(_batch_event(world))
    error = error_of(out)
    assert out["mcp"]["transformedGatewayResponse"]["body"]["id"] is None
    assert error["data"]["reason_code"] == "batch_unsupported"
    assert world.decisions()[0]["reason"] == "batch_unsupported"
    assert world.requests == []


def test_a_batch_under_log_only_passes_stripped_with_a_row(signer, hmac_key):
    world = World(signer, hmac_key, mode="log_only")
    out = world.run(_batch_event(world))
    body = out["mcp"]["transformedGatewayRequest"]["body"]
    assert isinstance(body, list) and "launchpad/principal" not in json.dumps(body)
    assert world.decisions()[0]["decision"] == "would_deny"


def test_a_batch_on_an_ungoverned_gateway_passes(signer, hmac_key):
    world = World(signer, hmac_key, mode="off")
    assert isinstance(world.run(_batch_event(world))["mcp"]["transformedGatewayRequest"][
        "body"], list)


def test_a_policy_evaluation_error_is_its_own_deny_reason_not_an_outage(world):
    """Decision deny + errors[0] == policy_evaluation_error."""
    for engine in world.engines:
        inner = engine._decide

        def decide(body, inner=inner):
            answer = inner(body)
            answer.update(decision="deny", stage_bt="deny",
                          errors=["policy_evaluation_error", "cedar: …"])
            return answer
        engine._decide = decide  # type: ignore[method-assign]
    error = error_of(world.run(call_event(world.token(), tool=STATELESS_TOOL)))
    assert error["message"] == contracts.deny_message("policy_evaluation_error: cedar: …")
    assert error["data"]["reason_code"] == "policy_evaluation_error"
    assert len(world.requests) == 1, "a decided deny is never retried on the other shard"
    # its RESPONSE still submits the error event (the engine decided the call)
    assert core.response_event({"error": {"code": -32002, "message": "x", "data": {
        "reason_code": "policy_evaluation_error"}}}) == ("error", {"ok": False})


def test_tools_list_over_the_engine_limit_is_unfiltered_with_one_warn_line(world):
    many = [f"hr-database___t{i}" for i in range(1025)]
    world.bundle["attachment"]["governed_actions"] = [
        f'AgentCore::Action::"{n}"' for n in many]
    world.bundle["version"] = 8
    world.publish(world.bundle)
    world.source.refresh(force=True)
    event = tools_list_response(world.token())
    event["mcp"]["gatewayResponse"]["body"]["result"]["tools"] = [{"name": n} for n in many]
    out = world.run(event)
    assert len(out["mcp"]["transformedGatewayResponse"]["body"]["result"]["tools"]) == 1025
    assert world.requests == []
    warns = [line["launchpad.policy.interceptor"] for line in world.audit
             if line.get("launchpad.policy.interceptor", {}).get("event") == "list_filter_skipped"]
    assert warns == [{"event": "list_filter_skipped", "level": "WARN", "ws": "default",
                      "governed": 1025, "limit": 1024}]


# ── the engine decided on another set than the bundle's ──────


def test_an_engine_answer_from_another_set_fails_closed_in_enforce(world):
    """An engine that ignored ``context.expect`` (or a shard ahead of the bundle) answers with
    its own ``policy_set_version``: in ``enforce`` that is the 409 ``set_mismatch`` case —
    deny ``temporal_set_mismatch`` + a forced bundle refresh — never a silent pass."""
    for engine in world.engines:
        engine.sets[ENGINE_ID] = "ps-99"  # the bundle says ps-17
    error = error_of(world.run(call_event(world.token(), tool=STATELESS_TOOL)))
    assert error is not None and error["data"]["reason_code"] == "temporal_set_mismatch"
    assert [d["decision"] for d in world.decisions()] == ["deny"]
    assert world.decisions()[0]["reason"] == "temporal_set_mismatch"


def test_an_engine_answer_from_another_set_is_a_note_in_log_only(signer, hmac_key):
    world = World(signer, hmac_key, mode="log_only")
    for engine in world.engines:
        engine.sets[ENGINE_ID] = "ps-99"
    out = world.run(call_event(world.token(), tool=STATELESS_TOOL))
    assert error_of(out) is None
    forwarded(out)
    (line,) = world.decisions()
    assert line["decision"] == "allow" and "ps-99" in (line["reason"] or "")


def test_the_response_invocation_settles_a_pending_refresh(world):
    """the RESPONSE event completes the refresh a REQUEST left in flight (the
    container was frozen the moment the REQUEST handler returned — modelled by a gated S3
    read), so the bundle is fresh for the next REQUEST without a fetch on its path."""
    import threading

    clock = [0.0]
    gate = threading.Event()
    real_fetch = world.source.fetch

    def gated(bucket: str, key: str) -> bytes:
        assert gate.wait(5), "test gate never released"
        return real_fetch(bucket, key)

    world.source.clock = lambda: clock[0]
    gate.set()
    world.run(call_event(world.token(), tool=STATELESS_TOOL))  # loads the bundle at t=0
    confirmed = world.source._confirmed_at
    gate.clear()
    world.source.fetch = gated
    clock[0] = 31.0
    world.run(call_event(world.token(), tool=STATELESS_TOOL))  # past the TTL: spawned, frozen
    assert world.source._in_flight is True
    # the container runs again for the RESPONSE invocation: the thread can only progress once
    # `settle` is entered (otherwise it would finish before the handler looks, a test race)
    real_settle = world.source.settle

    def settle(budget_s: float = bundle_mod.SETTLE_BUDGET_S) -> bool:
        gate.set()
        return real_settle(budget_s)

    world.source.settle = settle
    fixture = load_fixture("interceptor_events/response_tools_call_role.json")
    world.run(copy.deepcopy(fixture["event"]))
    assert world.source.settled == 1 and world.source._confirmed_at == 31.0 != confirmed
    assert world.source._in_flight is False


def test_settle_runs_only_on_the_response_path_never_on_a_request(world):
    """The REQUEST decision latency never carries a refresh: `settle` is called by RESPONSE
    invocations only; a REQUEST past the TTL spawns (frozen) and returns at once."""
    import threading

    clock = [0.0]
    gate = threading.Event()
    gate.set()
    real_fetch = world.source.fetch
    world.source.fetch = lambda bucket, key: (gate.wait(5), real_fetch(bucket, key))[1]
    world.source.clock = lambda: clock[0]
    calls: list[str] = []
    real_settle = world.source.settle

    def settle(budget_s: float = bundle_mod.SETTLE_BUDGET_S) -> bool:
        calls.append("settle")
        gate.set()
        return real_settle(budget_s)

    world.source.settle = settle
    world.run(call_event(world.token(), tool=STATELESS_TOOL))  # t=0: cold load
    clock[0] = 31.0
    gate.clear()  # S3 would stall: a REQUEST must not wait on it
    started = time.perf_counter()
    out = world.run(call_event(world.token(), tool=STATELESS_TOOL))
    assert time.perf_counter() - started < 0.5 and error_of(out) is None
    assert calls == [] and world.source._in_flight is True  # spawned, not settled, not waited
    clock[0] = 100.0
    world.run(call_event(world.token(), tool=STATELESS_TOOL))  # still under max_stale: cached
    assert calls == [] and world.source.settled == 0
    fixture = load_fixture("interceptor_events/response_tools_call_role.json")
    world.run(copy.deepcopy(fixture["event"]))  # the RESPONSE is where it settles
    assert calls == ["settle"] and world.source.settled == 1


def test_a_denied_request_leaves_no_response_and_fail_closed_holds_past_max_stale(world):
    """A denied REQUEST short-circuits — the gateway never invokes the RESPONSE slot, so no
    `settle` runs; with S3 down the next REQUEST past MAX_STALE still refreshes synchronously
    and is denied `bundle_stale` (fail closed)."""
    clock = [0.0]
    world.source.clock = lambda: clock[0]
    world.run(call_event(world.token(), tool=STATELESS_TOOL))  # t=0: loaded
    world.set_rule(lambda body: ("deny", "deny"))
    world.s3_down = True  # S3 is down from now on
    clock[0] = 40.0
    out = world.run(call_event(world.token(), tool=STATELESS_TOOL))  # past the TTL: spawned
    assert error_of(out)["data"]["reason_code"] == "policy"  # denied: no RESPONSE will follow
    deadline = time.monotonic() + 5  # the spawned refresh fails; nothing ever settles it
    while world.source._in_flight and time.monotonic() < deadline:
        time.sleep(0.01)
    assert world.source.settled == 0
    clock[0] = 121.0  # past MAX_STALE with no RESPONSE in between
    out = world.run(call_event(world.token(), tool=STATELESS_TOOL))
    error = error_of(out)
    assert error["data"]["reason_code"] == "bundle_stale"
