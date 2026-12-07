"""The Gateway interceptor and the COA delegation keys
(docs/cn/interfaces/coa-delegation.md): ``coa/user-token`` and
``coa/caller-ref`` reach the COA target and nothing else on the gateway; the interceptor
never reads the user's token, never logs it, and stamps the IAM-verified agent into the
caller reference."""

from __future__ import annotations

import copy
import json

import pytest

from app.policy.interceptor import core
from tests.coa_delegation.conftest import synthetic_jwt
from tests.policy_principal.conftest import hmac_key, signer  # noqa: F401 — fixtures
from tests.policy_principal.test_interceptor import (
    PAYOUT,
    STATELESS_TOOL,
    World,
    call_event,
)

TOKEN = synthetic_jwt("sub-runtime")  # what a runtime of its own puts under the key
CALLER = {"agentId": "self-reported", "sessionId": "s" * 40, "turn": "t-1",
          "userSub": "sub-ada"}
TOKEN_KEY, CALLER_KEY = "coa/user-token", "coa/caller-ref"
COA_TOOL = "coa___query"


@pytest.fixture(autouse=True)
def coa_target(monkeypatch):
    monkeypatch.setenv(core.COA_TARGET_ENV, "coa")


def message(method: str = "tools/call", name: str | None = COA_TOOL, **meta) -> dict:
    params: dict = {"_meta": {TOKEN_KEY: TOKEN, CALLER_KEY: dict(CALLER),
                              "launchpad/principal": "a.b.c", **meta}}
    if name is not None:
        params.update(name=name, arguments={"query": "revenue"})
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}


# ─── what the target sees ──────────────────────────────────────────────────────


def test_a_coa_call_as_the_runtime_wrote_it_loses_both_keys():
    """Amendment 18: what a runtime put under the keys never reaches COA."""
    body = message()
    out = core.stripped(body)
    assert "_meta" not in out["params"]
    assert "launchpad/principal" in body["params"]["_meta"]  # the event itself is not mutated


def test_a_coa_call_this_function_wrote_keeps_both_keys_and_loses_the_rest():
    body = message()
    written = core.with_user_token(body, token="sealed.by.hub", caller={"userSub": "sub-ada"})
    assert body == message()  # the event itself is not mutated
    out = core.stripped(written)
    assert out["params"]["_meta"] == {TOKEN_KEY: "sealed.by.hub",
                                      CALLER_KEY: {"userSub": "sub-ada"}}
    json.dumps(out)  # nothing of the bookkeeping is left: it serialises


@pytest.mark.parametrize("mark", [True, "launchpad/coa-written", {}, 1, None])
def test_a_runtime_cannot_claim_its_keys_were_written_here(mark):
    """The mark is an object of this process; nothing that arrives as JSON can be it."""
    body = message(**{"launchpad/coa-written": mark})
    out = core.stripped(body)
    assert "_meta" not in out["params"]
    assert TOKEN not in json.dumps(out)


def test_the_mark_does_not_survive_a_copy_made_outside_this_function():
    """Whatever copies or re-encodes a written body gets a body like a runtime's."""
    written = core.with_user_token(message(), token="sealed.by.hub", caller={})
    assert "_meta" not in core.stripped(copy.deepcopy(written))["params"]


@pytest.mark.parametrize("body", [
    message(name=PAYOUT), message(name="coax___query"), message(name="x___coa___query"),
    message(name="coa"), message("tools/list", None), message("initialize", None),
    message("prompts/get", COA_TOOL), message("tools/call", None),
    {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
     "params": {"name": ["coa___query"], "_meta": {TOKEN_KEY: TOKEN, CALLER_KEY: CALLER}}},
])
def test_everything_else_loses_both_keys(body):
    out = core.stripped(body)
    assert "_meta" not in out["params"]  # emptied, so dropped
    assert TOKEN not in json.dumps(out)


def test_other_meta_keys_of_another_tools_call_survive():
    out = core.stripped(message(name=PAYOUT, progressToken="p-1"))
    assert out["params"]["_meta"] == {"progressToken": "p-1"}


def test_a_batch_is_stripped_message_by_message():
    out = core.stripped([message(name=PAYOUT), message(), message("tools/list", None)])
    assert ["_meta" in m["params"] for m in out] == [False, False, False]


@pytest.mark.parametrize("target", ["", "  ", None])
def test_a_gateway_without_a_coa_target_passes_the_keys_to_nobody(monkeypatch, target):
    if target is None:
        monkeypatch.delenv(core.COA_TARGET_ENV)
    else:
        monkeypatch.setenv(core.COA_TARGET_ENV, target)
    assert "_meta" not in core.stripped(message())["params"]


def test_the_target_is_the_one_the_function_was_configured_with(monkeypatch):
    monkeypatch.setenv(core.COA_TARGET_ENV, "coa-data")
    old_target = core.with_user_token(message(), token="t", caller={})
    assert "_meta" not in core.stripped(old_target)["params"]  # written, but not COA's any more
    kept = core.stripped(core.with_user_token(message(name="coa-data___query"), token="t",
                                              caller={"userSub": "s"}))["params"]["_meta"]
    assert kept == {TOKEN_KEY: "t", CALLER_KEY: {"userSub": "s"}}


@pytest.mark.parametrize("body", [
    message(name=PAYOUT), message("tools/list", None),
    {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": COA_TOOL}},
    {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
     "params": {"name": COA_TOOL, "_meta": {CALLER_KEY: "not an object"}}},
    {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": COA_TOOL, "_meta": 7}},
    {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": 7},
    None, [], "text",
])
def test_stripping_touches_nothing_else_and_never_raises(body):
    before = copy.deepcopy(body)
    out = core.stripped(body)
    assert body == before
    assert TOKEN not in json.dumps(out) and '"coa/caller-ref": {' not in json.dumps(out)


# ─── through the handler ───────────────────────────────────────────────────────


def with_coa_keys(event: dict) -> dict:
    meta = event["mcp"]["gatewayRequest"]["body"]["params"].setdefault("_meta", {})
    meta[TOKEN_KEY] = TOKEN
    meta[CALLER_KEY] = dict(CALLER)
    return event


def forwarded(out: dict) -> dict:
    return out["mcp"]["transformedGatewayRequest"]["body"]


@pytest.fixture
def unguarded(signer, hmac_key) -> World:  # noqa: F811
    """No policy engine attached to the gateway: the interceptor passes every call."""
    return World(signer, hmac_key, mode="off")


def test_an_unguarded_gateway_still_hands_the_keys_to_the_coa_target_only(signer, hmac_key):  # noqa: F811
    from tests.coa_delegation.test_interceptor_identity import USER_TOKEN, gateway, person

    # a person's call (a verified principal token with the person's sealed token): the
    # interceptor writes both keys itself; what the runtime wrote is gone (amendment 18)
    unguarded = gateway(signer, hmac_key, "off")
    kept = forwarded(unguarded.run(with_coa_keys(call_event(person(unguarded), tool=COA_TOOL))))
    meta = kept["params"]["_meta"]
    assert meta[TOKEN_KEY] == USER_TOKEN and TOKEN not in json.dumps(kept)
    # the agent is the one the IAM caller maps to, the person the one the hub named
    assert meta[CALLER_KEY]["agentId"] == "ag_hrhelp01"
    assert meta[CALLER_KEY]["userSub"] == "sub-ada"
    assert "launchpad/principal" not in meta

    other = forwarded(unguarded.run(with_coa_keys(call_event(None, tool=STATELESS_TOOL))))
    assert TOKEN not in json.dumps(other) and CALLER_KEY not in json.dumps(other)


def test_an_allowed_call_of_another_tool_never_carries_the_users_coa_token(signer, hmac_key):  # noqa: F811
    world = World(signer, hmac_key)
    out = world.run(with_coa_keys(call_event(world.token())))
    body = forwarded(out)
    assert body["params"]["name"] == PAYOUT
    assert TOKEN not in json.dumps(body) and CALLER_KEY not in json.dumps(body)
    assert world.decisions()[0]["decision"] == "allow"


def test_a_log_only_gateway_strips_them_from_what_it_lets_through(signer, hmac_key):  # noqa: F811
    world = World(signer, hmac_key, mode="log_only")
    world.set_rule(lambda body: ("allow", "deny"))
    body = forwarded(world.run(with_coa_keys(call_event(world.token()))))
    assert TOKEN not in json.dumps(body)


def test_nothing_of_the_token_reaches_the_audit_lines_or_a_deny(signer, hmac_key):  # noqa: F811
    world = World(signer, hmac_key)
    world.set_rule(lambda body: ("allow", "deny"))
    denied = world.run(with_coa_keys(call_event(world.token())))
    from tests.coa_delegation.test_interceptor_identity import USER_TOKEN, gateway, person

    passed = gateway(signer, hmac_key, "off")
    out = passed.run(with_coa_keys(call_event(person(passed), tool=COA_TOOL)))
    assert "transformedGatewayRequest" in out["mcp"]
    # neither the token the runtime carried nor the one the hub sealed — nor the person's
    # subject — is in a deny or an audit line; the forwarded call alone holds the sealed one
    for text in (json.dumps(denied), json.dumps(world.audit), json.dumps(passed.audit)):
        for token in (TOKEN, USER_TOKEN):
            assert token not in text and token.split(".")[2] not in text
        assert "sub-ada" not in text and "sub-runtime" not in text
    assert TOKEN not in json.dumps(out)


def test_a_tools_list_never_forwards_them(unguarded):
    event = call_event(None, tool=COA_TOOL)
    request = event["mcp"]["gatewayRequest"]["body"]
    request["method"] = "tools/list"
    request["params"] = {"_meta": {TOKEN_KEY: TOKEN, CALLER_KEY: dict(CALLER)}}
    assert "_meta" not in forwarded(unguarded.run(event))["params"]

