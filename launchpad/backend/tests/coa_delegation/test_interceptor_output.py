"""What the gateway's interceptor SAYS about a call of the data target — its lines on
standard output (they become the function's log group) and its answer to the gateway —
never holds the value of a credential it handles: the principal token the runtime sent, the
sealed value inside it, the person's token it opened, a token an agent's own code wrote.

Every path is walked with marked values through the function's own entry point
(``handler.handle``) and its own output function (``handler._audit``, captured from
standard output): a call that is sent, calls that are refused for each kind of reason, a
call a POLICY stops after the token was opened, a failure inside the function, a batch, a
``tools/list`` and the response half.

The one place the person's token may appear is ``_meta["coa/user-token"]`` of the request
the gateway forwards to the data service — exactly once.
"""

from __future__ import annotations

import base64
import dataclasses
import json

import pytest

from app.policy.contracts import codec
from app.policy.interceptor import core, handler
from tests.coa_delegation.conftest import synthetic_jwt
from tests.coa_delegation.test_interceptor_identity import (
    COA_TOOL,
    SEAL_KEY,
    STATES,
    STRANGER_ARN,
    TOKEN_KEY,
    coa_event,
    gateway,
    person,
)
from tests.policy_principal.conftest import hmac_key, signer  # noqa: F401 — fixtures
from tests.policy_principal.test_interceptor import (
    STATELESS_TOOL,
    World,
    call_event,
    response_event,
)

# marked, so a hit in the output names what leaked
USER_TOKEN = synthetic_jwt("sub-ada", mark="the-persons-data-token")
FORGED = synthetic_jwt("sub-mallory", mark="written-by-the-agents-code")


@pytest.fixture(autouse=True)
def coa_target(monkeypatch):
    monkeypatch.setenv(core.COA_TARGET_ENV, "coa")


def speaking(world: World) -> World:
    """``world`` whose lines also go through the function's real output function."""
    def audit(line: dict) -> None:
        world.audit.append(line)
        handler._audit(line)

    world.deps = dataclasses.replace(world.deps, audit=audit)
    return world


def needles(principal_token: str | None) -> dict[str, str]:
    """The credential values of one call, each with a name for the failure message."""
    found = {"the person's token": USER_TOKEN, "its claims": USER_TOKEN.split(".")[1],
             "its signature": USER_TOKEN.split(".")[2],
             "the agent's own token": FORGED, "the agent's own claims": FORGED.split(".")[1],
             "the seal key (hex)": SEAL_KEY.hex(),
             "the seal key (base64)": base64.b64encode(SEAL_KEY).decode()}
    if principal_token:
        _header, claims_part, signature = principal_token.split(".")
        found |= {"the principal token": principal_token,
                  "the principal token's claims": claims_part,
                  "the principal token's signature": signature}
        sealed = (codec.decode_unverified(principal_token)[1].get("coa") or {}).get("v")
        if sealed:
            found["the sealed value"] = sealed
    return found


def assert_silent(principal_token: str | None, **haystacks: str) -> None:
    for where, text in haystacks.items():
        for what, needle in needles(principal_token).items():
            assert needle not in text, f"{what} reached {where}"


def lines_of(world: World, capsys) -> str:
    """Everything the function wrote: its captured standard output, checked to be the
    lines the world collected."""
    written = capsys.readouterr().out
    assert [json.loads(line) for line in written.splitlines()] == world.audit
    return written


# ─── a call that is sent ───────────────────────────────────────────────────────


@pytest.mark.parametrize("state", STATES)
def test_a_call_that_is_sent_names_the_token_once_and_only_to_the_data_service(
        signer, hmac_key, state, capsys):  # noqa: F811
    world = speaking(gateway(signer, hmac_key, state))
    token = person(world, user_token=USER_TOKEN)
    out = world.run(coa_event(token, user_token=FORGED))
    written = lines_of(world, capsys)
    if state != "off":
        assert "launchpad.policy.decision" in written  # the path does write a line
    assert_silent(token, lines=written)
    # the answer to the gateway: the person's token exactly once, where the data service
    # reads it — and neither the principal token nor what the agent's code wrote
    forwarded = out["mcp"]["transformedGatewayRequest"]["body"]
    assert forwarded["params"]["_meta"][TOKEN_KEY] == USER_TOKEN
    answer = json.dumps(out)
    assert answer.count(USER_TOKEN) == 1
    rest = answer.replace(USER_TOKEN, "")
    for what, needle in needles(token).items():
        if needle not in USER_TOKEN:
            assert needle not in rest, f"{what} reached the forwarded request"


@pytest.mark.parametrize("state", STATES)
def test_another_tools_call_carries_none_of_it_on(signer, hmac_key, state, capsys):  # noqa: F811
    """A turn's other Gateway calls carry the same principal token — sealed value and
    all — and a runtime may write the COA keys onto them."""
    world = speaking(gateway(signer, hmac_key, state))
    token = person(world, user_token=USER_TOKEN)
    event = call_event(token, tool=STATELESS_TOOL)
    event["mcp"]["gatewayRequest"]["body"]["params"]["_meta"][TOKEN_KEY] = FORGED
    out = world.run(event)
    assert_silent(token, lines=lines_of(world, capsys), answer=json.dumps(out))


# ─── calls that are refused ────────────────────────────────────────────────────


def _no_token(world: World) -> str:
    return person(world, user_token=None, why="token_unavailable")


def _no_claim(world: World) -> str:
    return person(world, user_token=None)


def _sealed_with_another_key(world: World) -> str:
    return person(world, user_token=USER_TOKEN, key=bytes(reversed(SEAL_KEY)))


def _altered_signature(world: World) -> str:
    token = person(world, user_token=USER_TOKEN)
    return token[:-4] + ("AAAA" if not token.endswith("AAAA") else "BBBB")


REFUSALS = {
    "the hub sealed no token and said why": (_no_token, "coa_identity_required", None),
    "the hub sealed nothing": (_no_claim, "coa_identity_required", None),
    "a sealed value this gateway cannot open": (
        _sealed_with_another_key, "coa_identity_required", None),
    "a principal token that does not verify": (_altered_signature, "principal_invalid", None),
    "a caller the gateway does not know": (
        lambda world: person(world, user_token=USER_TOKEN), "coa_identity_required",
        STRANGER_ARN),
}


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("case", sorted(REFUSALS))
def test_a_refused_call_says_why_and_repeats_nothing_it_was_handed(
        signer, hmac_key, state, case, capsys):  # noqa: F811
    world = speaking(gateway(signer, hmac_key, state))
    make, code, arn = REFUSALS[case]
    token = make(world)
    out = world.run(coa_event(token, user_token=FORGED, arn=arn))
    assert "transformedGatewayRequest" not in out["mcp"]
    error = out["mcp"]["transformedGatewayResponse"]["body"]["error"]
    assert error["data"]["reason_code"] == code
    written = lines_of(world, capsys)
    assert '"decision":"deny"' in written  # the refusal is on record
    assert_silent(token, lines=written, answer=json.dumps(out))


@pytest.mark.parametrize("state", STATES)
def test_a_call_without_a_principal_token_is_refused_as_quietly(
        signer, hmac_key, state, capsys):  # noqa: F811
    world = speaking(gateway(signer, hmac_key, state))
    out = world.run(coa_event(None, user_token=FORGED))
    assert "transformedGatewayRequest" not in out["mcp"]
    assert_silent(None, lines=lines_of(world, capsys), answer=json.dumps(out))


# ─── a call a policy stops, after the token was opened ─────────────────────────
#
# The identity rule passed: the function opened the sealed token and wrote it onto the
# request. Then the gateway's policy engine has its say, and the helpers that write a
# policy's deny (`_refuse`, `_failure`, `_conflict`, `_session_required`) are handed that
# request — the clear token is in it.


def _no_policy_governs_the_data_tool(signer, hmac_key, mode) -> World:  # noqa: F811
    """An engine attached, and no policy says anything about the data tool: the default
    deny, decided by the function itself."""
    world = gateway(signer, hmac_key, mode)
    world.bundle["attachment"]["governed_actions"] = [
        action for action in world.bundle["attachment"]["governed_actions"]
        if "coa___" not in action]
    world.publish(world.bundle)
    return world


def _the_engine_denies_after_the_tool(signer, hmac_key, mode) -> World:  # noqa: F811
    world = gateway(signer, hmac_key, mode)
    world.set_rule(lambda body: ("allow", "deny"))
    return world


def _the_engine_denies_before_the_tool(signer, hmac_key, mode) -> World:  # noqa: F811
    world = gateway(signer, hmac_key, mode)
    world.set_rule(lambda body: ("deny", "allow"))
    return world


def _the_engine_cannot_be_asked(signer, hmac_key, mode) -> World:  # noqa: F811
    world = gateway(signer, hmac_key, mode)
    for engine in world.engines:
        engine.slow_s = 60.0  # a timeout on every shard: the function decides (`_failure`)
    return world


POLICY_STOPS = {
    "no policy governs the data tool": (_no_policy_governs_the_data_tool, "_refuse"),
    "the engine denies after the tool": (_the_engine_denies_after_the_tool, None),
    "the engine denies before the tool": (_the_engine_denies_before_the_tool, None),
    "the engine cannot be asked": (_the_engine_cannot_be_asked, "_failure"),
}
DENY_HELPERS = ("_refuse", "_failure", "_conflict", "_session_required")


@pytest.fixture
def handed(monkeypatch) -> set[str]:
    """Which of the deny helpers were handed a request that holds the opened token."""
    seen: set[str] = set()
    for name in DENY_HELPERS:
        real = getattr(core, name)

        def wrapped(body, *args, _real=real, _name=name, **kwargs):
            if USER_TOKEN in json.dumps(body, default=str):
                seen.add(_name)
            return _real(body, *args, **kwargs)

        monkeypatch.setattr(core, name, wrapped)
    return seen


@pytest.mark.parametrize("mode", ["enforce", "log_only"])
@pytest.mark.parametrize("case", sorted(POLICY_STOPS))
def test_a_policy_stop_after_the_token_was_opened_writes_nothing_of_it(
        signer, hmac_key, case, mode, capsys, handed):  # noqa: F811
    make, helper = POLICY_STOPS[case]
    world = speaking(make(signer, hmac_key, mode))
    token = person(world, user_token=USER_TOKEN)
    out = world.run(coa_event(token, user_token=FORGED))
    forwarded = out["mcp"].get("transformedGatewayRequest")
    if mode == "enforce":
        assert forwarded is None, out  # stopped: the call is not sent
        answer = json.dumps(out)
    else:
        # log_only: sent on, with the token the function wrote — and only there
        assert forwarded["body"]["params"]["_meta"][TOKEN_KEY] == USER_TOKEN
        assert json.dumps(out).count(USER_TOKEN) == 1
        answer = json.dumps({key: value for key, value in out["mcp"].items()
                             if key != "transformedGatewayRequest"})
    if helper is not None:
        # the walk is the one this test is about: that helper did hold the opened token
        assert helper in handed, sorted(handed)
    written = lines_of(world, capsys)
    assert "launchpad.policy.decision" in written  # the stop is on record
    assert_silent(token, lines=written, answer=answer)


# ─── a failure inside the function ─────────────────────────────────────────────


@pytest.mark.parametrize("state", STATES)
def test_a_failure_that_holds_the_token_in_its_message_is_reported_by_its_type_alone(
        signer, hmac_key, state, capsys, monkeypatch):  # noqa: F811
    """The worst case for an error path: the exception's own text holds what was opened."""
    world = speaking(gateway(signer, hmac_key, state))
    token = person(world, user_token=USER_TOKEN)
    opened = core.coa_delegation_of

    def fails(bundle, claims, agent_id):
        user_token, _reference = opened(bundle, claims, agent_id)
        raise RuntimeError(f"cannot write {user_token} for {claims}")

    monkeypatch.setattr(core, "coa_delegation_of", fails)
    out = world.run(coa_event(token, user_token=FORGED))
    assert "transformedGatewayRequest" not in out["mcp"]  # a data call is never sent on
    written = lines_of(world, capsys)
    assert '"event":"internal_error"' in written and '"error":"RuntimeError"' in written
    assert_silent(token, lines=written, answer=json.dumps(out))


def test_a_gateway_whose_bundle_cannot_be_read_denies_without_a_word_of_the_request(
        signer, hmac_key, capsys):  # noqa: F811
    world = speaking(gateway(signer, hmac_key, "enforce"))
    token = person(world, user_token=USER_TOKEN)
    world.s3_down = True
    out = world.run(coa_event(token, user_token=FORGED))
    assert "transformedGatewayRequest" not in out["mcp"]
    written = lines_of(world, capsys)
    assert "bundle_unavailable" in written
    assert_silent(token, lines=written, answer=json.dumps(out))


def test_an_engine_that_cannot_be_asked_denies_without_a_word_of_the_request(
        signer, hmac_key, capsys):  # noqa: F811
    world = speaking(gateway(signer, hmac_key, "enforce"))
    token = person(world, user_token=USER_TOKEN)
    for engine in world.engines:
        engine.slow_s = 60.0  # slower than the client's budget: a timeout on every shard
    out = world.run(coa_event(token, user_token=FORGED))
    assert "transformedGatewayRequest" not in out["mcp"]
    assert_silent(token, lines=lines_of(world, capsys), answer=json.dumps(out))


# ─── a batch, a listing, the response half ─────────────────────────────────────


@pytest.mark.parametrize("state", STATES)
def test_a_batch_with_a_data_call_is_denied_whole_and_quoted_nowhere(
        signer, hmac_key, state, capsys):  # noqa: F811
    world = speaking(gateway(signer, hmac_key, state))
    token = person(world, user_token=USER_TOKEN)
    event = coa_event(token, user_token=FORGED)
    request = event["mcp"]["gatewayRequest"]
    other = call_event(token, tool=STATELESS_TOOL)["mcp"]["gatewayRequest"]["body"]
    request["body"] = [request["body"], {**other, "id": 2}]
    out = world.run(event)
    assert "transformedGatewayRequest" not in out["mcp"]
    written = lines_of(world, capsys)
    assert "batch_unsupported" in written
    assert_silent(token, lines=written, answer=json.dumps(out))


@pytest.mark.parametrize("state", STATES)
def test_the_response_half_writes_nothing_of_the_request_it_is_shown(
        signer, hmac_key, state, capsys):  # noqa: F811
    """The gateway shows the response interceptor the request again. Should that be the
    request as it was forwarded — the person's token on it — nothing of it is written."""
    world = speaking(gateway(signer, hmac_key, state))
    token = person(world, user_token=USER_TOKEN)
    world.run(coa_event(token, user_token=FORGED))  # the call itself: opens the session
    capsys.readouterr()
    world.audit.clear()
    event = response_event(token, tool=COA_TOOL)
    event["mcp"]["gatewayRequest"]["body"]["params"]["_meta"][TOKEN_KEY] = USER_TOKEN
    world.run(event)
    assert_silent(token, lines=lines_of(world, capsys))


# ─── the harness itself ────────────────────────────────────────────────────────


def test_the_needles_are_the_values_these_walks_really_handle(signer, hmac_key):  # noqa: F811
    """A leak test is worth what its needles are: the sealed value is in the principal
    token, opens to the marked token, and the marked tokens are the ones in the request."""
    world = gateway(signer, hmac_key, "off")
    token = person(world, user_token=USER_TOKEN)
    found = needles(token)
    assert {"the principal token", "the sealed value", "the person's token"} <= set(found)
    assert all(len(needle) >= 20 for needle in found.values())
    event = coa_event(token, user_token=FORGED)
    assert token in json.dumps(event) and FORGED in json.dumps(event)
    out = world.run(event)
    assert out["mcp"]["transformedGatewayRequest"]["body"]["params"]["_meta"][TOKEN_KEY] == \
        USER_TOKEN
