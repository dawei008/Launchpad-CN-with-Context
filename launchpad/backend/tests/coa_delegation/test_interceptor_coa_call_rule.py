"""The ways round the interceptor's rule for a COA call (contract amendment 17): a call
anywhere in a batch, what is not a tool call by name, which names count as the COA target,
and what an enforcing gateway does when the function fails or cannot start.
"""

from __future__ import annotations

import copy

import pytest

from app.policy.interceptor import core
from tests.coa_delegation.test_interceptor_identity import (  # noqa: F401 — fixtures
    COA_TOOL,
    STATES,
    coa_event,
    coa_target,
    gateway,
)
from tests.policy_principal.conftest import hmac_key, signer  # noqa: F401 — fixtures
from tests.policy_principal.test_interceptor import PAYOUT, STATELESS_TOOL, call_event, error_of


def _other(tool: str = STATELESS_TOOL, request_id: int = 2) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "method": "tools/call",
            "params": {"name": tool, "arguments": {}}}


def _coa_body(world) -> dict:
    """A COA call that names nobody: no principal token, no user token."""
    return coa_event(None, user_token=None)["mcp"]["gatewayRequest"]["body"]


# ─── a COA call hidden among other calls ──────────────────────────────────────────


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("position", ["first", "middle", "last", "only", "twice"])
def test_a_coa_call_anywhere_in_a_batch_stops_the_whole_batch(signer, hmac_key, state,  # noqa: F811
                                                             position):
    world = gateway(signer, hmac_key, state)
    coa = _coa_body(world)
    batch = {"first": [coa, _other(), _other(request_id=3)],
             "middle": [_other(), coa, _other(request_id=3)],
             "last": [_other(), _other(request_id=3), coa],
             "only": [coa],
             "twice": [coa, _other(), copy.deepcopy(coa)]}[position]
    event = coa_event(None, user_token=None)
    event["mcp"]["gatewayRequest"]["body"] = batch
    out = world.run(event)
    assert "transformedGatewayRequest" not in out["mcp"], (state, position, out)
    error = error_of(out)
    assert error is not None and error["data"]["reason_code"] == "batch_unsupported"


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("item", [
    [{"jsonrpc": "2.0", "id": 9, "method": "tools/call",
      "params": {"name": COA_TOOL, "arguments": {}}}],          # a batch inside a batch
    {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": [COA_TOOL]},   # params a list
    {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": [COA_TOOL]}},
], ids=["nested-batch", "params-as-a-list", "name-as-a-list"])
def test_what_is_not_a_call_of_a_tool_by_name_is_not_taken_for_a_coa_call(
        signer, hmac_key, state, item):  # noqa: F811
    """The reason passing them is safe: these shapes are not ``tools/call`` of a tool
    named by a string — the Gateway cannot route them to a target, the COA target included.
    The interceptor leaves them to the Gateway's own answer: such a batch is treated like
    any batch without a COA call (passed on an unguarded or ``log_only`` gateway,
    ``batch_unsupported`` under ``enforce``)."""
    world = gateway(signer, hmac_key, state)
    event = coa_event(None, user_token=None)
    event["mcp"]["gatewayRequest"]["body"] = [_other(), item]
    out = world.run(event)
    if state == "enforce":
        assert error_of(out)["data"]["reason_code"] == "batch_unsupported"
    else:
        assert "transformedGatewayRequest" in out["mcp"], out


# ─── the target's name, written another way ───────────────────────────────────────


@pytest.mark.parametrize("name", ["COA___query", "Coa___query", " coa___query", "coa__query",
                                  "coa____query", "coa.query", "coa___"])
def test_which_names_the_rule_takes_for_the_coa_target(signer, hmac_key, name):  # noqa: F811
    """The rule is ``name.startswith("<target>___")``, byte for byte. A name that
    differs in case, spacing or separator is "another tool" to the interceptor and is passed
    on an unguarded gateway — which is right only because the Gateway resolves
    ``<target>___<tool>`` exactly (to be confirmed on a real gateway; COA refuses the call
    itself whatever the interceptor did). ``coa____query`` and ``coa___`` DO begin with the
    prefix and are held to the rule."""
    world = gateway(signer, hmac_key, "off")
    event = call_event(None, tool=name)
    out = world.run(event)
    if name.startswith("coa___"):
        assert error_of(out)["data"]["reason_code"] == "coa_identity_required", name
    else:
        assert "transformedGatewayRequest" in out["mcp"], name


@pytest.mark.parametrize("method", ["tools/list", "TOOLS/CALL", "tools/call ", "tools.call",
                                    "resources/read", "prompts/get", "initialize"])
def test_a_coa_tool_named_under_another_method_is_not_a_call(signer, hmac_key, method):  # noqa: F811
    """Only ``tools/call`` invokes a tool. A request of any other method that
    carries the COA tool's name is passed to the Gateway unchanged in every state — it reads
    no data, because nothing but ``tools/call`` reaches a target (to be confirmed on a real
    gateway for the two look-alike spellings)."""
    for state in STATES:
        world = gateway(signer, hmac_key, state)
        event = coa_event(None, user_token=None)
        event["mcp"]["gatewayRequest"]["body"]["method"] = method
        out = world.run(event)
        assert "transformedGatewayRequest" in out["mcp"], (state, method, out)
        assert world.decisions() == []


# ─── a function that fails does not fail open ──────────────────────────────────────


def _two_payouts_by_a_member(world) -> dict:
    """A batch of two calls of the tool the set forbids members (``pol_payoutadm``)."""
    event = call_event(world.token(), tool=PAYOUT)
    one = event["mcp"]["gatewayRequest"]["body"]
    event["mcp"]["gatewayRequest"]["body"] = [one, dict(copy.deepcopy(one), id=3)]
    return event


def test_an_enforcing_gateway_denies_a_batch_while_the_function_works(signer, hmac_key):  # noqa: F811
    world = gateway(signer, hmac_key, "enforce")
    out = world.run(_two_payouts_by_a_member(world))
    assert "transformedGatewayRequest" not in out["mcp"], out
    assert error_of(out)["data"]["reason_code"] == "batch_unsupported"


def test_an_enforcing_gateway_does_not_send_a_batch_when_the_function_fails(
        signer, hmac_key, monkeypatch):  # noqa: F811
    """The same batch, and the function fails before it decided anything (here: reading the
    caller's role). A single call in that situation is denied, and so is the batch (the
    one failure rule of ``handler._fallback``; ``test_interceptor_failure_rule.py``)."""
    world = gateway(signer, hmac_key, "enforce")
    event = _two_payouts_by_a_member(world)

    def broken(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(core, "role_name", broken)
    single = call_event(world.token(), tool=PAYOUT)
    assert error_of(world.run(single))["data"]["reason_code"] == "interceptor_error"
    out = world.run(event)
    assert "transformedGatewayRequest" not in out["mcp"], (
        "the batch with two calls of a forbidden tool was passed to the gateway unchecked")


# ─── the function cannot even start (no dependencies, no `Call`) ──────────────────


@pytest.mark.parametrize("shape", ["single", "batch", "batch-of-one"])
def test_a_function_that_cannot_start_sends_no_coa_call(monkeypatch, shape):
    """When the dependencies cannot be
    built — the function's environment is wrong, the bundle reader cannot be made — there is
    no ``Call`` at all, and the never-raise wrapper must still not send a COA call, alone or
    in a batch. Driven through the Lambda entry point itself."""
    from app.policy.interceptor import handler

    def no_dependencies(*_a, **_k):
        raise RuntimeError("LAUNCHPAD_POLICY_BUCKET is not set")

    monkeypatch.setattr(handler, "deps", no_dependencies)
    event = coa_event(None, user_token=None)
    coa = event["mcp"]["gatewayRequest"]["body"]
    if shape != "single":
        event["mcp"]["gatewayRequest"]["body"] = [_other(), coa] if shape == "batch" else [coa]
    out = handler.handler(event, None)
    assert "transformedGatewayRequest" not in out["mcp"], (shape, out)
    assert error_of(out)["data"]["reason_code"] == "interceptor_error"
