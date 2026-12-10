"""The hub's side of the sealed path (contract amendment 18; ``services/coa_seal.py``,
``coa_delegation.Delegation.claim``, ``principal_mint.with_coa``): where the gateway of a
turn has an interceptor, the person's COA token is sealed into the principal token and
NOTHING of it is handed to the runtime — whatever the agent's method. Where it has none,
no token is traded at all and the turn says why.

Every test opens what the hub signed with the interceptor's own code (``core.on_request``
through the real handler), so the two sides are checked against each other, not against a
description.
"""

from __future__ import annotations

import json

import pytest

from app.core.config import get_settings
from app.core.db import SessionLocal
from app.policy.contracts import codec
from app.policy.interceptor import core
from app.services import (
    coa_delegation,
    coa_seal,
    mcp_client,
    policy_gateway_state,
    principal_mint,
)
from app.services.policy_entities import Principal
from tests.coa_delegation.conftest import (
    ADA,
    GW,
    SESSION,
    WS,
    Interceptor,
    make_agent,
    principal_of,
    signed_in,
    turn,
)

BUILTIN_ADMIN = type("I", (), {"username": "operator", "role": "admin", "user_id": None})()


@pytest.fixture(autouse=True)
def _data_target(coa_target):
    """Every test here runs the interceptor configured for the data target."""


sealed_turn = turn  # the suite's gateway is the one the `attached` fixture attaches to


def _principal_of_payload(data) -> str:
    return data.payloads()[-1]["launchpad"]["principal"]


# ── a platform template's turn on a gateway with an interceptor ────────────────


@pytest.mark.parametrize("method", ["harness", "zip_runtime"])
def test_the_runtime_gets_the_principal_token_and_nothing_else(
        browser, provider, admin, data, carrier_on, attached, method):
    """The plain ``zip_runtime`` template reads data as the person without a line of its
    own; the Harness does not hold the person's token either."""
    user = signed_in(browser, provider, admin)
    agent = make_agent(method)
    sealed_turn(agent, principal_of(user))
    launchpad = data.payloads()[-1]["launchpad"]
    assert "coa" not in launchpad  # nothing for the carrier's COA half to carry
    token = launchpad["principal"]
    _header, claims = codec.decode_unverified(token)
    coa = claims["coa"]
    assert set(coa) == {"sub", "k", "v", "ref"} and coa["sub"] == ADA["sub"]
    assert coa["ref"]["sessionId"] == SESSION and coa["ref"]["entry"] == "console"
    assert len(coa["ref"]["turn"]) == 32
    sent = json.dumps(data.payloads()[-1])
    assert len(token) <= codec.MAX_TOKEN_CHARS
    # … and the interceptor, with the gateway's key, writes exactly it onto the COA call
    out = Interceptor(attached, carrier_on, agent).call(token)
    meta = out["transformedGatewayRequest"]["body"]["params"]["_meta"]
    opened = meta["coa/user-token"]
    # the person's token — nor its signature — is nowhere in what the runtime received
    assert opened.count(".") == 2 and opened not in sent
    assert opened.split(".")[2] not in sent
    import jwt

    body = jwt.decode(opened, options={"verify_signature": False})
    assert body["sub"] == ADA["sub"] and body["aud"] == "coa-mcp-delegated"
    assert meta["coa/caller-ref"] == {"agentId": agent.id, "userSub": ADA["sub"], **coa["ref"]}
    assert len(provider.refreshes) == 1  # one trade per turn


def test_what_the_runtime_writes_under_the_keys_buys_nothing(
        browser, provider, admin, data, carrier_on, attached):
    user = signed_in(browser, provider, admin)
    agent = make_agent("zip_runtime")
    sealed_turn(agent, principal_of(user))
    token = _principal_of_payload(data)
    gate = Interceptor(attached, carrier_on, agent)
    out = gate.call(token, carried={"coa/user-token": "forged.by.agent",
                                    "coa/caller-ref": {"userSub": "sub-somebody-else"}})
    meta = out["transformedGatewayRequest"]["body"]["params"]["_meta"]
    assert meta["coa/user-token"] != "forged.by.agent"
    assert meta["coa/caller-ref"]["userSub"] == ADA["sub"]
    # another tool on the same gateway gets neither
    other = gate.call(token, tool="hr___lookup",
                      carried={"coa/user-token": "forged.by.agent"})
    assert "coa/" not in json.dumps(other)


def test_listing_the_open_data_domains_is_a_call_of_the_data_target_too(
        browser, provider, admin, data, carrier_on, attached):
    """The data target's seventh tool, ``list_data_domains`` (which data domains are open to
    agents AND granted to the asker), reads nothing but answers per person: it is a tool of
    the data target like the six that read data, recognised by the same ``<target>___``
    prefix. The person's own token is written onto the call; what the agent carried under
    the keys is dropped."""
    import jwt

    user = signed_in(browser, provider, admin)
    agent = make_agent("zip_runtime")
    sealed_turn(agent, principal_of(user))
    token = _principal_of_payload(data)
    gate = Interceptor(attached, carrier_on, agent)
    out = gate.call(token, tool="coa___list_data_domains",
                    carried={"coa/user-token": "forged.by.agent",
                             "coa/caller-ref": {"userSub": "sub-somebody-else"}})
    body = out["transformedGatewayRequest"]["body"]
    assert body["params"]["name"] == "coa___list_data_domains"
    meta = body["params"]["_meta"]
    opened = meta["coa/user-token"]
    assert opened != "forged.by.agent" and "forged.by.agent" not in json.dumps(out)
    claims = jwt.decode(opened, options={"verify_signature": False})
    assert claims["sub"] == ADA["sub"] and claims["aud"] == "coa-mcp-delegated"
    assert meta["coa/caller-ref"]["userSub"] == ADA["sub"]
    assert meta["coa/caller-ref"]["agentId"] == agent.id
    # without a principal token the same call is refused before it reaches the data target
    refused = gate.call(None, tool="coa___list_data_domains",
                        carried={"coa/user-token": "forged.by.agent"})
    assert "transformedGatewayRequest" not in refused
    assert "forged.by.agent" not in json.dumps(refused)
    assert "coa_identity_required" in json.dumps(refused)


def test_the_sealed_token_is_no_use_to_another_agents_role(
        browser, provider, admin, data, carrier_on, attached):
    user = signed_in(browser, provider, admin)
    agent, other = make_agent("zip_runtime"), make_agent("zip_runtime", name="other")
    sealed_turn(agent, principal_of(user))
    out = Interceptor(attached, carrier_on, other).call(_principal_of_payload(data))
    assert out["transformedGatewayResponse"]["body"]["error"]["data"]["reason_code"] == \
        "principal_invalid"  # agent_not_in_audience


def test_two_people_on_one_agent_each_get_their_own(
        browser, provider, admin, data, carrier_on, attached, app):
    from tests.coa_delegation.conftest import console

    ada = signed_in(browser, provider, admin)
    bob = signed_in(console(app), provider, admin,
                    {"sub": "sub-bob", "email": "bob@example.test", "name": "Bob"})
    agent = make_agent("zip_runtime")
    gate = Interceptor(attached, carrier_on, agent)
    seen = {}
    for user in (ada, bob, ada):
        sealed_turn(agent, principal_of(user))
        meta = gate.call(_principal_of_payload(data))[
            "transformedGatewayRequest"]["body"]["params"]["_meta"]
        import jwt

        opened = jwt.decode(meta["coa/user-token"], options={"verify_signature": False})
        assert opened["sub"] == meta["coa/caller-ref"]["userSub"] == user.idp_subject
        seen[user.idp_subject] = meta["coa/user-token"]
    assert len(seen) == 2


# ── no token to seal: the claim says why, and the call is refused ──────────────


def _refusal(out: dict) -> dict:
    assert "transformedGatewayRequest" not in out, out
    return out["transformedGatewayResponse"]["body"]["error"]


def test_the_builtin_administrator_has_no_token_to_seal(provider, data, carrier_on, attached):
    agent = make_agent("zip_runtime")
    sealed_turn(agent, Principal.from_identity(BUILTIN_ADMIN))
    token = _principal_of_payload(data)
    assert codec.decode_unverified(token)[1]["coa"] == {"why": "builtin_admin"}
    error = _refusal(Interceptor(attached, carrier_on, agent).call(token))
    assert error["data"]["reason_code"] == "coa_identity_required"
    assert "built-in administrator" in error["message"]
    assert provider.refreshes == []


def test_an_unreachable_provider_is_a_turn_whose_coa_calls_are_refused(
        browser, provider, admin, data, carrier_on, attached):
    user = signed_in(browser, provider, admin)
    provider.down = True
    agent = make_agent("harness")
    sealed_turn(agent, principal_of(user))
    token = _principal_of_payload(data)
    assert codec.decode_unverified(token)[1]["coa"] == {"why": "token_unavailable"}
    error = _refusal(Interceptor(attached, carrier_on, agent).call(token))
    assert "(reason: token_unavailable). " in error["message"]


@pytest.mark.parametrize(("method", "extra"), [
    ("zip_runtime", {"code_bundle": {"s3_uri": "s3://b/k.zip"}}),  # a converted bundle
    ("zip_runtime", {"protocol": "a2a"}),
    ("byoc", {}),
])
def test_code_the_platform_did_not_render_is_sealed_nothing(
        browser, provider, admin, data, carrier_on, attached, method, extra):
    """Converted bundles, A2A agents and BYOC: the hub seals nothing for them and does
    not ask the provider; the claim says ``unsupported_runtime``."""
    user = signed_in(browser, provider, admin)
    agent = make_agent(method)
    with SessionLocal() as db:
        row = db.get(type(agent), agent.id)
        row.spec = {**row.spec, **extra}
        db.commit()
        db.refresh(row)
        db.expunge(row)
        agent = row
    delegation = coa_delegation.for_turn(agent, principal_of(user), session_id=SESSION,
                                         workspace=WS)
    assert delegation.sealed and delegation.token is None
    assert delegation.caller["noUserReason"] == "unsupported_runtime"
    assert provider.refreshes == []
    assert delegation.claim({"p": {"kind": "user"}, "jti": "j", "ws": "w", "agt": "a"}) == {
        "why": "unsupported_runtime"}


def test_a_gateway_whose_seal_key_cannot_be_had_refuses_rather_than_carries(
        browser, provider, admin, data, carrier_on, attached):
    user = signed_in(browser, provider, admin)
    for key in [k for k in attached.objects if "seal-keys/" in k[1]]:
        del attached.objects[key]
    coa_seal.reset_cache()
    agent = make_agent("harness")
    sealed_turn(agent, principal_of(user))
    launchpad = data.payloads()[-1]["launchpad"]
    assert "coa" not in launchpad  # never carried by the runtime instead
    assert codec.decode_unverified(launchpad["principal"])[1]["coa"] == {
        "why": "seal_unavailable"}


def test_a_token_too_large_to_carry_is_refused_with_that_reason(
        browser, provider, admin, data, carrier_on, attached, monkeypatch):
    user = signed_in(browser, provider, admin)
    monkeypatch.setattr(codec, "MAX_TOKEN_CHARS", 1500)  # the sealed token alone is longer
    agent = make_agent("zip_runtime")
    sealed_turn(agent, principal_of(user))
    launchpad = data.payloads()[-1]["launchpad"]
    assert "coa" not in launchpad  # … and it is not handed to the runtime instead
    assert len(launchpad["principal"]) <= 1500
    assert codec.decode_unverified(launchpad["principal"])[1]["coa"] == {
        "why": "token_too_large"}


# ── the choice is the hub's, by gateway ───────────────────────────────────────


@pytest.mark.parametrize("method", ["harness", "zip_runtime"])
def test_a_gateway_without_an_interceptor_is_handed_no_token_by_any_way(
        browser, provider, admin, data, carrier_on, s3, method):
    """No interceptor, no data: the provider is asked for nothing, the Runtime request holds
    a caller reference and the reason, and the principal token states the same reason."""
    user = signed_in(browser, provider, admin)
    sealed_turn(make_agent(method), principal_of(user))
    launchpad = data.payloads()[-1]["launchpad"]
    assert set(launchpad["coa"]) == {"tools", "gateway", "caller"}
    assert launchpad["coa"]["caller"]["noUserReason"] == "interceptor_missing"
    assert codec.decode_unverified(launchpad["principal"])[1]["coa"] == {
        "why": "interceptor_missing"}
    assert provider.refreshes == [] and provider.access_tokens == []


def test_a_detached_interceptor_is_no_token_again(
        browser, provider, admin, data, carrier_on, attached):
    user = signed_in(browser, provider, admin)
    with SessionLocal() as db:
        policy_gateway_state.record_detach(db, GW)
        db.commit()
    sealed_turn(make_agent("harness"), principal_of(user))
    coa = data.payloads()[-1]["launchpad"]["coa"]
    assert "token" not in coa and coa["caller"]["noUserReason"] == "interceptor_missing"
    assert provider.refreshes == []


def test_the_ledger_says_no_interceptor_and_one_is_in_the_path_all_the_same(
        browser, provider, admin, data, carrier_on, attached):
    """The path is chosen by the hub's ledger, not by the gateway's live state. Should the
    two disagree this way (an attach that got as far as the gateway and not as far as the
    ledger), the interceptor is handed a token that seals nothing: it refuses, names the
    hub's reason, and drops the reference the runtime carried."""
    user = signed_in(browser, provider, admin)
    with SessionLocal() as db:
        policy_gateway_state.record_detach(db, GW)
        db.commit()
    agent = make_agent("harness")
    sealed_turn(agent, principal_of(user))
    launchpad = data.payloads()[-1]["launchpad"]
    out = Interceptor(attached, carrier_on, agent).call(
        launchpad["principal"], carried={"coa/caller-ref": launchpad["coa"]["caller"]})
    assert "transformedGatewayRequest" not in out, out
    error = out["transformedGatewayResponse"]["body"]["error"]
    assert error["data"]["reason_code"] == "coa_identity_required"
    assert "(reason: interceptor_missing). " in error["message"]


def test_an_agent_without_a_coa_tool_is_sealed_nothing(
        browser, provider, admin, data, carrier_on, attached):
    user = signed_in(browser, provider, admin)
    agent = make_agent("zip_runtime", tools=[{"type": "gateway", "name": "hr"}])
    sealed_turn(agent, principal_of(user))
    assert "coa" not in codec.decode_unverified(_principal_of_payload(data))[1]
    assert provider.refreshes == []
    # its code calling a COA tool it never declared is refused: nothing was sealed for it
    error = _refusal(Interceptor(attached, carrier_on, agent).call(_principal_of_payload(data)))
    assert "(reason: not_stated)" in error["message"]


# ── the console's own call ─────────────────────────────────────────────────────


def test_trying_a_coa_tool_in_the_console_seals_the_token_too(
        browser, provider, admin, carrier_on, attached, monkeypatch):
    from tests.coa_delegation.test_turn import _Response

    user = signed_in(browser, provider, admin)
    sent: list[dict] = []
    monkeypatch.setattr(mcp_client, "_signed_headers", lambda _ws, _body, extra: dict(extra))
    monkeypatch.setattr(mcp_client.httpx, "post",
                        lambda _url, content, **_kw: sent.append(json.loads(content))
                        or _Response())
    mcp_client.tools_call(WS, "coa___query", {"query": "revenue"}, principal=principal_of(user))
    meta = sent[-1]["params"]["_meta"]
    assert set(meta) == {"launchpad/principal"}  # the hub puts no COA key on its own call
    claims = codec.decode_unverified(meta["launchpad/principal"])[1]
    assert claims["agt"] == "hub" and claims["coa"]["sub"] == ADA["sub"]
    assert claims["coa"]["ref"] == {"turn": claims["coa"]["ref"]["turn"], "entry": "console"}
    assert get_settings().policy_gateway_interceptor


HUB_ROLE_ARN = "arn:aws-cn:iam::111122223333:role/launchpad-cn-ops-cn-northwest-1-t1"


def _through_the_interceptor(monkeypatch, gateway: Interceptor) -> list[dict]:
    """The hub's own call answered by the function's own code, as the gateway would: what
    the hub sent goes in as the hub role's call, what the function answered comes back."""
    answers: list[dict] = []

    class Answer:
        status_code = 200
        headers = {"content-type": "application/json"}

        def __init__(self, body: dict) -> None:
            self.text = json.dumps(body)

        def raise_for_status(self) -> None:
            return None

    def post(_url, content, **_kw):
        body = json.loads(content)
        out = gateway.call(body["params"]["_meta"].get("launchpad/principal"),
                           tool=body["params"]["name"], arn=HUB_ROLE_ARN)
        answers.append(out)
        return Answer(out["transformedGatewayResponse"]["body"])

    monkeypatch.setattr(mcp_client, "_signed_headers", lambda _ws, _body, extra: dict(extra))
    monkeypatch.setattr(mcp_client.httpx, "post", post)
    return answers


def test_the_builtin_administrator_trying_a_coa_tool_is_told_why(
        provider, carrier_on, attached, monkeypatch):
    """The interceptor's refusal reaches whoever tries the tool by its reason — the word
    the hub stated in the principal token, read back from what the function's own code
    said — and not as `400 gateway.rpc_error`."""
    from app.core.errors import AppError

    agent = make_agent("zip_runtime")
    answers = _through_the_interceptor(monkeypatch, Interceptor(attached, carrier_on, agent))
    with pytest.raises(AppError) as refused:
        mcp_client.tools_call(WS, "coa___query", {"query": "revenue"},
                              principal=Principal.from_identity(BUILTIN_ADMIN))
    assert _refusal(answers[-1])["data"]["reason_code"] == "coa_identity_required"
    error = refused.value
    assert (error.code, error.status_code) == ("gateway.data_identity_required", 403)
    assert error.detail["reason"] == "builtin_admin" and error.detail["tool"] == "coa___query"
    assert error.message == core.coa_refusal_text(core.COA_NO_USER_TOKEN, "builtin_admin")
    assert provider.refreshes == []


def test_a_person_whose_token_cannot_be_sealed_is_told_to_ask_again(
        browser, provider, admin, carrier_on, attached, monkeypatch):
    """The same answer for a reason that passes on its own: 503, not 403."""
    from app.core.errors import AppError

    user = signed_in(browser, provider, admin)
    agent = make_agent("zip_runtime")
    _through_the_interceptor(monkeypatch, Interceptor(attached, carrier_on, agent))

    def no_key(*_a, **_k):
        raise coa_seal.SealUnavailable("seal_key_missing")

    monkeypatch.setattr(coa_seal, "key_for_sealing", no_key)
    with pytest.raises(AppError) as refused:
        mcp_client.tools_call(WS, "coa___query", {"query": "revenue"}, principal=principal_of(user))
    error = refused.value
    assert (error.code, error.status_code) == ("gateway.data_identity_required", 503)
    assert error.detail["reason"] == "seal_unavailable"


# ── a turn that outlives its fifteen minutes ───────────────────────────────────


def _renewing(agent, user, data):
    """The turn's delegation and its ONE renewable credential, as the invoke chain makes
    them (``invoke._carry_turn_credentials``)."""
    delegation = coa_delegation.for_turn(agent, principal_of(user), session_id=SESSION,
                                         workspace=WS)
    token = principal_mint.mint_for_turn(agent, principal_of(user), session_id="lpp-" + "a" * 60,
                                         channel="chat", delegation=delegation)
    return delegation, token, principal_mint.renewable(agent, token, delegation)


def _opened(gate: Interceptor, token: str) -> str:
    return gate.call(token)["transformedGatewayRequest"]["body"]["params"]["_meta"][
        "coa/user-token"]


@pytest.mark.parametrize("method", ["harness", "zip_runtime"])
def test_a_renewal_seals_a_freshly_traded_token_into_the_new_principal_token(
        browser, provider, admin, data, carrier_on, attached, method):
    user = signed_in(browser, provider, admin)
    agent = make_agent(method)
    delegation, token, credential = _renewing(agent, user, data)
    assert credential.expires_in == 900.0
    gate = Interceptor(attached, carrier_on, agent)
    first = _opened(gate, token)
    renewed, lifetime = credential.renew()
    assert lifetime == 900.0 and len(provider.refreshes) == 2  # the refresh grant again
    old, new = (codec.decode_unverified(t)[1] for t in (token, renewed))
    assert new["jti"] != old["jti"] and new["sid"] == old["sid"] and new["p"] == old["p"]
    assert new["coa"]["v"] != old["coa"]["v"] and new["coa"]["ref"] == old["coa"]["ref"]
    second = _opened(gate, renewed)
    assert second != first and second.count(".") == 2
    # the old sealed value does not open inside the new token (it is bound to the old jti)
    forged = dict(new, coa=dict(new["coa"], v=old["coa"]["v"]))
    out = gate.call(principal_mint._sign(forged))
    assert out["transformedGatewayResponse"]["body"]["error"]["data"]["reason_code"] == \
        "coa_identity_required"


def test_the_credential_is_due_when_the_first_of_the_two_runs_out(
        browser, provider, admin, data, carrier_on, attached, monkeypatch):
    user = signed_in(browser, provider, admin)
    from tests import oidc_fakes

    monkeypatch.setattr(oidc_fakes, "ACCESS_TOKEN_LIFESPAN_S", 300)  # a provider's shorter token
    agent = make_agent("zip_runtime")
    _delegation, _token, credential = _renewing(agent, user, data)
    assert credential.expires_in == 300.0
    _renewed, lifetime = credential.renew()
    assert lifetime == 300.0


def test_a_provider_that_cannot_be_asked_mid_turn_renews_the_token_without_data(
        browser, provider, admin, data, carrier_on, attached):
    """The policy half goes on; the data half is refused, with the reason — never the old
    sealed value again, and never the token by another way."""
    user = signed_in(browser, provider, admin)
    agent = make_agent("zip_runtime")
    _delegation, _token, credential = _renewing(agent, user, data)
    provider.down = True
    renewed, _lifetime = credential.renew()
    assert codec.decode_unverified(renewed)[1]["coa"] == {"why": "token_unavailable"}
    error = Interceptor(attached, carrier_on, agent).call(renewed)[
        "transformedGatewayResponse"]["body"]["error"]
    assert "(reason: token_unavailable). " in error["message"]


def test_a_person_the_provider_turns_away_mid_turn_gets_no_renewal(
        browser, provider, admin, data, carrier_on, attached):
    from app.services import turn_credentials

    user = signed_in(browser, provider, admin)
    agent = make_agent("harness")
    _delegation, _token, credential = _renewing(agent, user, data)
    provider.disabled.add(ADA["sub"])
    with pytest.raises(turn_credentials.Refused):
        credential.renew()
