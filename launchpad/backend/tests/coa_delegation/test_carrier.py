"""The COA delegation inside the runtime (docs/cn/interfaces/coa-delegation.md):
the carrier both Harness templates ship puts ``coa/user-token`` / ``coa/caller-ref``
into ``_meta`` of the ``tools/call`` requests to the COA target on the workspace's Gateway —
and into nothing else: no other tool, no ``tools/list``, no other server, no later turn; the
payload the turn's own code sees no longer holds the token."""

from __future__ import annotations

import ast
import asyncio
import dataclasses
import json

import httpx
import pytest
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

from app.deployer import harness_local
from app.schemas import model_catalog
from app.schemas.agent import AgentSpec
from app.services import harness_convert as hc
from app.templates import gateway_support, principal_support
from tests.coa_delegation.conftest import synthetic_jwt
from tests.conftest import ws_ctx

GATEWAY = "https://gw-t1.gateway.bedrock-agentcore.cn-northwest-1.amazonaws.com.cn/mcp"
WS = ws_ctx({"gateway_url": GATEWAY, "gateway_id": "gw-t1", "artifacts_bucket": "b",
             "memory_id": "mem-1"}, region="cn-northwest-1")
LITELLM_MODEL = "litellm.deepseek-v3.2"
TOKEN = synthetic_jwt("sub-ada")
PRINCIPAL = synthetic_jwt("hub", alg="ES256", psid="psid-1")
CALLER = {"agentId": "agt1", "sessionId": "s" * 40, "turn": "t-1", "userSub": "sub-ada"}
TOKEN_KEY, CALLER_KEY, PRINCIPAL_KEY = "coa/user-token", "coa/caller-ref", "launchpad/principal"
TEMPLATES = ("launchpad", "deepseek")


def coa(**overrides) -> dict:
    return {"tools": "coa___", "gateway": GATEWAY, "caller": dict(CALLER), "token": TOKEN,
            **overrides}


def payload(**launchpad) -> dict:
    return {"prompt": "hi", "launchpad": {"coa": coa(), **launchpad}}


def call(method: str = "tools/call", name: str | None = "coa___query", rpc_id: int = 1) -> dict:
    message: dict = {"jsonrpc": "2.0", "id": rpc_id, "method": method}
    if name is not None:
        message["params"] = {"name": name, "arguments": {"query": "revenue by region"}}
    return message


def request(message, url: str = GATEWAY) -> httpx.Request:
    return httpx.Request("POST", url, content=json.dumps(message).encode())


@pytest.fixture(autouse=True)
def litellm_model():
    """An OpenAI-compatible chat row: the DeepSeek Harness template needs one."""
    base = model_catalog.current()
    template = next(r for r in base.models.values() if r.kind == model_catalog.MODEL_KIND_CHAT)
    row = dataclasses.replace(
        template, model_id=LITELLM_MODEL, provider="litellm",
        provider_kind=model_catalog.PROVIDER_OPENAI_COMPATIBLE, api_model_name="deepseek-v3.2",
        base_url="https://litellm.example/v1", credential_provider="launchpad-litellm",
        default=False)
    model_catalog.publish(model_catalog.extended(base, models={row.model_id: row}))
    yield row
    model_catalog.reset()


def bundle_of(template: str) -> harness_local.HarnessBundle:
    spec = AgentSpec(
        name=f"analyst-{template}", method="harness", harness_template=template,
        model_id=LITELLM_MODEL, system_prompt="Answer with the company's data.",
        tools=[{"type": "gateway", "name": "coa",
                "config": {"tools": ["coa___query", "coa___list_metrics"]}},
               {"type": "gateway", "name": "hr-database", "config": {}}])
    return harness_local.render_harness_bundle(spec, WS, principal_carrier=True)


@pytest.fixture(params=TEMPLATES)
def bundle(request) -> harness_local.HarnessBundle:
    return bundle_of(request.param)


@pytest.fixture
def carrier(bundle) -> dict:
    """The carrier module exactly as the bundle ships it."""
    scope: dict = {}
    exec(compile(bundle.files[f"{hc.PRINCIPAL_MODULE_NAME}.py"], "carrier.py", "exec"), scope)  # noqa: S102
    return scope


def sent(carrier: dict, message, url: str = GATEWAY) -> dict | list:
    """The JSON-RPC body the transport would sign for `message`."""
    return json.loads(carrier["_launchpad_with_principal"](request(message, url)).content)


def meta_of(body: dict) -> dict:
    return (body.get("params") or {}).get("_meta") or {}


# ─── both templates ship the same carrier, in front of the same transport ──────


def test_both_templates_ship_the_carrier_the_turn_wrapper_and_the_signing_hook(bundle):
    shipped = bundle.files[f"{hc.PRINCIPAL_MODULE_NAME}.py"]
    assert shipped == principal_support.render_carrier_source()
    main = bundle.files["main.py"]
    fns = [fn for fn in ast.parse(main).body
           if isinstance(fn, ast.AsyncFunctionDef) and fn.name == "invoke"]
    assert len(fns) == 1 and [ast.unparse(d) for d in fns[0].decorator_list] == ["app.entrypoint"]
    # the entrypoint is the turn-scoped wrapper: whatever drives the turn (the Strands loop
    # or the DeepSeek Harness runtime) runs inside it, after the delegation was taken out
    assert ast.unparse(fns[0].body[0]) == (
        "async for event in launchpad_principal_turn(payload, "
        f"{hc.PRINCIPAL_UNSCOPED_NAME}(payload, context)):\n    yield event")
    client = bundle.files["mcp_client/client.py"]
    assert hc.PRINCIPAL_CLIENT_IMPORT in client
    assert client.count("request = _launchpad_with_principal(request)") == 1
    assert gateway_support.render_sigv4_transport(principal_carrier=True).strip() in client


def test_the_two_templates_share_every_module_that_touches_the_gateway():
    plain, deepseek = bundle_of("launchpad"), bundle_of("deepseek")
    for rel in (f"{hc.PRINCIPAL_MODULE_NAME}.py", "mcp_client/client.py"):
        assert plain.files[rel] == deepseek.files[rel], rel


# ─── what a COA call carries ───────────────────────────────────────────────────


def test_a_call_to_a_coa_tool_carries_the_token_and_the_caller_reference(carrier):
    carrier["launchpad_set_principal"](payload())
    body = sent(carrier, call())
    assert meta_of(body) == {CALLER_KEY: CALLER, TOKEN_KEY: TOKEN}
    # never a tool argument: the model's arguments are exactly what it wrote
    assert body["params"]["arguments"] == {"query": "revenue by region"}
    assert body["params"]["name"] == "coa___query"


def test_the_principal_token_and_the_delegation_ride_together(carrier):
    carrier["launchpad_set_principal"](payload(principal=PRINCIPAL))
    signed = carrier["_launchpad_with_principal"](request(call()))
    assert meta_of(json.loads(signed.content)) == {
        PRINCIPAL_KEY: PRINCIPAL, CALLER_KEY: CALLER, TOKEN_KEY: TOKEN}
    assert signed.headers["x-amzn-bedrock-agentcore-policy-session-id"] == "psid-1"
    assert signed.headers["content-length"] == str(len(signed.content))


def test_a_turn_without_a_user_carries_only_the_reference(carrier):
    reference = {"agentId": "agt1", "sessionId": "s" * 40, "turn": "t-2",
                 "noUserReason": "api_key"}
    carrier["launchpad_set_principal"](
        {"launchpad": {"coa": {"tools": "coa___", "gateway": GATEWAY, "caller": reference}}})
    assert meta_of(sent(carrier, call())) == {CALLER_KEY: reference}


# ─── and what must never carry it ──────────────────────────────────────────────


@pytest.mark.parametrize("message", [
    call(name="hr-database___list_employees"),  # another target of the same gateway
    call(name="coa"), call(name="coax___query"), call(name="x___coa___query"),
    call("tools/list", None), call("initialize", None), call("notifications/initialized", None),
    call("tools/call", None),
    call("prompts/get", "coa___query"), call("tools/list", "coa___query"),  # not a tools/call
    {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": 7}},
])
def test_no_other_request_carries_any_of_it(carrier, message):
    carrier["launchpad_set_principal"](payload())
    req = request(message)
    assert carrier["_launchpad_with_principal"](req) is req  # signed as it was


def test_another_tool_carries_the_principal_token_but_not_the_users_coa_token(carrier):
    carrier["launchpad_set_principal"](payload(principal=PRINCIPAL))
    for message in (call(name="hr-database___list_employees"), call("tools/list", None)):
        assert meta_of(sent(carrier, message)) == {PRINCIPAL_KEY: PRINCIPAL}


@pytest.mark.parametrize("url", [
    "https://other-gw.gateway.bedrock-agentcore.cn-northwest-1.amazonaws.com.cn/mcp",
    "https://mcp.example.org/mcp",  # a remote MCP server that calls a tool `coa___query`
    GATEWAY + "/extra", GATEWAY.replace("https://", "https://evil.example/"),
])
def test_only_the_gateway_the_delegation_was_issued_for_ever_sees_it(carrier, url):
    carrier["launchpad_set_principal"](payload())
    req = request(call(), url)
    assert carrier["_launchpad_with_principal"](req) is req
    assert TOKEN.encode() not in carrier["launchpad_principal_body"](req.content, url)


def test_the_body_helper_without_a_url_never_adds_the_delegation(carrier):
    """BYOC's ``launchpad_principal_body(body)``: the principal only."""
    carrier["launchpad_set_principal"](payload(principal=PRINCIPAL))
    body = json.loads(carrier["launchpad_principal_body"](json.dumps(call()).encode()))
    assert meta_of(body) == {PRINCIPAL_KEY: PRINCIPAL}


def test_a_batch_is_decided_message_by_message(carrier):
    carrier["launchpad_set_principal"](payload())
    batch = sent(carrier, [call(name="hr-database___x", rpc_id=1), call(rpc_id=2),
                           call("tools/list", None, 3)])
    assert [bool(meta_of(m)) for m in batch] == [False, True, False]
    assert meta_of(batch[1])[TOKEN_KEY] == TOKEN


@pytest.mark.parametrize("value", [
    None, "token", 7, [], {"tools": "coa___", "caller": CALLER, "token": TOKEN},  # no gateway
    {"tools": "", "gateway": GATEWAY, "caller": CALLER, "token": TOKEN},
    {"tools": "coa___", "gateway": GATEWAY, "caller": "agt1", "token": TOKEN},
])
def test_a_delegation_that_is_not_the_hubs_shape_is_dropped_whole(carrier, value):
    turn_payload = {"launchpad": {"coa": value}}
    carrier["launchpad_set_principal"](turn_payload)
    req = request(call())
    assert carrier["_launchpad_with_principal"](req) is req
    assert "coa" not in turn_payload["launchpad"]


# ─── scoped to the turn, gone from the payload ─────────────────────────────────


def test_the_delegation_is_taken_out_of_the_payload_the_turn_sees(carrier):
    turn_payload = payload(principal=PRINCIPAL, bundle="b:1")
    carrier["launchpad_set_principal"](turn_payload)
    assert turn_payload["launchpad"] == {"principal": PRINCIPAL, "bundle": "b:1"}
    assert TOKEN not in json.dumps(turn_payload)


def test_the_turn_wrapper_sets_it_for_the_turn_and_clears_it_after(carrier):
    seen: list = []

    async def turn_body(turn_payload):
        seen.append(json.dumps(turn_payload))  # what the entrypoint's own code can read
        seen.append(meta_of(sent(carrier, call())))
        yield "event"

    async def run():
        turn_payload = payload()
        events = [e async for e in carrier["launchpad_principal_turn"](
            turn_payload, turn_body(turn_payload))]
        assert events == ["event"]

    asyncio.run(run())
    assert TOKEN not in seen[0] and seen[1][TOKEN_KEY] == TOKEN
    req = request(call())
    assert carrier["_launchpad_with_principal"](req) is req  # the turn is over


def test_a_turn_that_fails_still_clears_it(carrier):
    async def broken(_payload):
        yield "event"
        raise RuntimeError("the model call failed")

    async def run():
        async for _ in carrier["launchpad_principal_turn"](payload(), broken(None)):
            pass

    with pytest.raises(RuntimeError):
        asyncio.run(run())
    req = request(call())
    assert carrier["_launchpad_with_principal"](req) is req


def test_a_later_turn_without_a_delegation_inherits_nothing(carrier):
    carrier["launchpad_set_principal"](payload())
    carrier["launchpad_set_principal"]({"prompt": "next", "launchpad": {"principal": PRINCIPAL}})
    assert meta_of(sent(carrier, call())) == {PRINCIPAL_KEY: PRINCIPAL}
    carrier["launchpad_set_principal"]({"prompt": "third"})
    req = request(call())
    assert carrier["_launchpad_with_principal"](req) is req


def test_the_next_users_turn_replaces_the_previous_users_token(carrier):
    carrier["launchpad_set_principal"](payload())
    other = synthetic_jwt("sub-bob")
    carrier["launchpad_set_principal"]({"launchpad": {"coa": coa(
        token=other, caller={**CALLER, "userSub": "sub-bob", "turn": "t-9"})}})
    meta = meta_of(sent(carrier, call()))
    assert meta[TOKEN_KEY] == other and meta[CALLER_KEY]["userSub"] == "sub-bob"
    assert TOKEN not in json.dumps(meta)


# ─── the transport signs what it sends ─────────────────────────────────────────


def test_the_sigv4_transport_signs_the_body_with_the_delegation(carrier):
    class Frozen:
        access_key, secret_key, token = "AKIDEXAMPLE", "secret", "session-token"

    class Session:
        def get_credentials(self):
            return type("C", (), {"get_frozen_credentials": lambda self: Frozen()})()

    seen: dict = {}
    scope = dict(carrier)
    scope.update({
        "boto3": type("B", (), {"Session": Session}), "SigV4Auth": SigV4Auth,
        "AWSRequest": AWSRequest, "httpx": httpx,
        "streamablehttp_client": lambda url, auth: seen.update(url=url, auth=auth),
    })
    exec(gateway_support.render_sigv4_transport(principal_carrier=True), scope)  # noqa: S102
    scope["launchpad_set_principal"](payload())
    scope["_launchpad_sigv4_streamablehttp"](GATEWAY, "cn-northwest-1")
    signed = next(seen["auth"].auth_flow(request(call())))
    assert meta_of(json.loads(signed.content)) == {CALLER_KEY: CALLER, TOKEN_KEY: TOKEN}
    assert signed.headers["content-length"] == str(len(signed.content))
    assert signed.headers["authorization"].startswith("AWS4-HMAC-SHA256")
    # the token is in the signed body and nowhere in the headers
    assert all(TOKEN not in value for value in signed.headers.values())
    untouched = next(seen["auth"].auth_flow(request(call(name="hr-database___x"))))
    assert TOKEN.encode() not in untouched.content
