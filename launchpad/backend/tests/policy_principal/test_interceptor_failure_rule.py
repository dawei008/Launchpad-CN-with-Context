"""What a request is answered when the interceptor itself fails on it (``handler._fallback``;
contract amendment 18): ONE rule for a single ``tools/call`` and
for a batch that holds one.

* a call of the COA target that was not found to be a person's is never sent;
* any other ``tools/call`` is sent on only where nothing is enforced — the gateway is known
  to be ``LOG_ONLY`` or to have no policy engine attached — and denied ``interceptor_error``
  under ``ENFORCE`` and while the gateway's state is not known;
* a request without a ``tools/call`` goes on.

Every case runs the real handler; the ``enforce`` ones also hold against the
real engine (``test_interceptor_real_engine.py``).
"""

from __future__ import annotations

import copy

import pytest

from app.policy.interceptor import core, handler
from tests.coa_delegation.test_interceptor_identity import (  # noqa: F401 — fixtures
    COA_TOOL,
    coa_event,
    coa_target,
    gateway,
)
from tests.policy_principal.conftest import hmac_key, signer  # noqa: F401 — fixtures
from tests.policy_principal.test_interceptor import PAYOUT, STATELESS_TOOL, call_event, error_of

STATES = ["off", "log_only", "enforce"]
PASSES = {"off": True, "log_only": True, "enforce": False}
SHAPES = ["single", "batch", "batch-of-one"]


def _shaped(event: dict, shape: str) -> dict:
    """``event`` as a single call, as a batch of that call and another, or a batch of one."""
    one = event["mcp"]["gatewayRequest"]["body"]
    if shape == "batch":
        event["mcp"]["gatewayRequest"]["body"] = [one, dict(copy.deepcopy(one), id=3)]
    elif shape == "batch-of-one":
        event["mcp"]["gatewayRequest"]["body"] = [one]
    return event


def _break(monkeypatch, where: str) -> None:
    """The function fails AFTER it read the bundle (``role``: resolving the caller) or
    BEFORE it could (``bundle``: the source itself raises something unforeseen)."""
    def boom(*_a, **_k):
        raise RuntimeError("boom")

    if where == "role":
        monkeypatch.setattr(core, "role_name", boom)
    else:
        monkeypatch.setattr(core.BundleSource, "get", boom)


def _sent(out: dict) -> bool:
    return "transformedGatewayRequest" in out["mcp"]


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("state", STATES)
def test_a_failure_after_the_bundle_was_read_follows_the_gateways_state(
        signer, hmac_key, monkeypatch, state, shape):  # noqa: F811
    world = gateway(signer, hmac_key, state)
    _break(monkeypatch, "role")
    out = world.run(_shaped(call_event(world.token(), tool=PAYOUT), shape))
    assert _sent(out) is PASSES[state], (state, shape, out)
    if not PASSES[state]:
        assert error_of(out)["data"]["reason_code"] == "interceptor_error"
    # one line says what failed, under which state, and what became of the request
    assert world.audit[-1] == {"launchpad.policy.interceptor": {
        "event": "internal_error", "error": "RuntimeError", "mode": state,
        "outcome": "passed" if PASSES[state] else "denied"}}
    assert world.decisions() == []  # nothing was decided


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("state", STATES)
def test_a_failure_before_the_gateways_state_is_known_sends_no_call(
        signer, hmac_key, monkeypatch, state, shape):  # noqa: F811
    """The bundle was never read: the function cannot tell an enforcing gateway from an
    unguarded one, so no call goes on — whatever the gateway really is."""
    world = gateway(signer, hmac_key, state)
    _break(monkeypatch, "bundle")
    out = world.run(_shaped(call_event(world.token(), tool=STATELESS_TOOL), shape))
    assert not _sent(out), (state, shape, out)
    assert error_of(out)["data"]["reason_code"] == "interceptor_error"
    assert world.audit[-1]["launchpad.policy.interceptor"] == {
        "event": "internal_error", "error": "RuntimeError", "mode": "unknown",
        "outcome": "denied"}


@pytest.mark.parametrize("where", ["role", "bundle"])
@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("state", STATES)
def test_a_coa_call_is_never_sent_on_a_failure(signer, hmac_key, monkeypatch, state, shape,  # noqa: F811
                                               where):
    world = gateway(signer, hmac_key, state)
    _break(monkeypatch, where)
    event = coa_event(world.token())
    if shape == "batch":  # the COA call beside another tool's call
        one = event["mcp"]["gatewayRequest"]["body"]
        other = call_event(world.token(), tool=STATELESS_TOOL)["mcp"]["gatewayRequest"]["body"]
        event["mcp"]["gatewayRequest"]["body"] = [dict(other, id=9), one]
    else:
        event = _shaped(event, shape)
    out = world.run(event)
    assert not _sent(out), (state, shape, where, out)
    assert error_of(out)["data"]["reason_code"] == "interceptor_error"


@pytest.mark.parametrize("where", ["role", "bundle"])
@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("method", ["initialize", "tools/list", "notifications/initialized"])
def test_a_request_without_a_call_goes_on_whatever_failed(signer, hmac_key, monkeypatch,  # noqa: F811
                                                          state, method, where):
    gateway(signer, hmac_key, state)
    _break(monkeypatch, where)
    # these do not reach the broken step by themselves: the wrapper is asked directly, as
    # `handle` asks it when the function failed
    single = {"mcp": {"gatewayRequest": {"body": {"jsonrpc": "2.0", "id": 1, "method": method}}}}
    batch = {"mcp": {"gatewayRequest": {"body": [
        {"jsonrpc": "2.0", "id": 1, "method": method},
        {"jsonrpc": "2.0", "method": "notifications/initialized"}]}}}
    for event in (single, batch):
        for call in (None, core.Call(request_id="r", gateway_arn=None, mode="enforce")):
            out = handler._fallback(event, call)
            assert _sent(out), (state, method, out)


def test_a_batch_holding_one_call_among_other_methods_is_a_call(signer, hmac_key,  # noqa: F811
                                                                monkeypatch):
    """A ``tools/call`` hidden behind an ``initialize`` in one batch is still a call."""
    world = gateway(signer, hmac_key, "enforce")
    _break(monkeypatch, "role")
    event = call_event(world.token(), tool=PAYOUT)
    one = event["mcp"]["gatewayRequest"]["body"]
    event["mcp"]["gatewayRequest"]["body"] = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize"}, one]
    out = world.run(event)
    assert not _sent(out), out


def test_a_response_passes_through_on_a_failure(signer, hmac_key, monkeypatch):  # noqa: F811
    world = gateway(signer, hmac_key, "enforce")
    monkeypatch.setattr(core, "on_response", lambda *_a, **_k: 1 / 0)
    monkeypatch.setattr(handler, "on_response", lambda *_a, **_k: 1 / 0)
    event = {"mcp": {"gatewayRequest": {"body": {"jsonrpc": "2.0", "id": 1,
                                                  "method": "tools/call",
                                                  "params": {"name": COA_TOOL}}},
                     "gatewayResponse": {"statusCode": 200, "body": {"jsonrpc": "2.0", "id": 1,
                                                                     "result": {"ok": True}}}}}
    out = world.run(event)
    assert out["mcp"]["transformedGatewayResponse"]["body"]["result"] == {"ok": True}
    assert world.audit[-1]["launchpad.policy.interceptor"]["outcome"] == "passed"
