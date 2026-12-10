"""The user's COA token on a turn (docs/cn/interfaces/coa-delegation.md):
fetched once per turn with the sign-in's refresh token, SEALED into the turn's principal
token for the gateway's interceptor — the Runtime request holds nothing else of it — absent,
with the reason, where there is no user, never traded for the service identity once the
provider turned the user away, and not fetched at all for a gateway without its interceptor.

What "the turn carries" is read where COA would read it: the turn's principal token is put
through the interceptor's own code (``test_sealed_turn.Interceptor``) and the two ``_meta``
keys it writes are the assertion's subject."""

from __future__ import annotations

import json
import time

import jwt
import pytest

from app.core.config import get_settings
from app.core.db import SessionLocal
from app.core.errors import AppError
from app.policy.contracts import codec
from app.routers import auth
from app.services import coa_delegation, idp_directory, mcp_client, policy_gateway_state
from app.services.agentcore import runtime as rt
from app.services.policy_entities import Principal
from tests import oidc_fakes
from tests.coa_delegation.conftest import (
    ADA,
    BOB,
    GATEWAY_URL,
    GW,
    HR_REF,
    SESSION,
    WS,
    Interceptor,
    at_gateway,
    console,
    make_agent,
    oidc_rows,
    principal_of,
    principal_token_of,
    signed_in,
    turn,
    why_of,
)
from tests.oidc_fakes import CLIENT_ID, ISSUER

BUILTIN_ADMIN = type("I", (), {"username": "operator", "role": "admin", "user_id": None})()


def live(client) -> bool:
    """Whether the console session on `client` is still accepted."""
    return client.get("/api/auth/status").json()["authenticated"] is True


def claims_of(provider, token: str) -> dict:
    """The access token as COA verifies it (contract §3): signature, issuer, audience."""
    return jwt.decode(token, provider.key.public_key(), algorithms=["RS256"],
                      audience=oidc_fakes.DELEGATED_AUDIENCE, issuer=ISSUER)


# ─── the refresh token is kept server-side, sealed ─────────────────────────────


def test_sign_in_keeps_the_refresh_token_sealed_and_only_in_the_ledger(
        browser, provider, admin):
    user = signed_in(browser, provider, admin)
    rows = oidc_rows(user.id)
    assert len(rows) == 1
    issued = provider.refresh_tokens()
    assert rows[0].refresh_token and rows[0].refresh_token not in issued
    assert coa_delegation.unseal(rows[0].refresh_token) in issued
    # nothing of it reaches the browser: cookies are the session and the opaque handle
    for value in browser.cookies.values():
        assert all(token not in value for token in issued)


def test_a_provider_that_issues_no_refresh_token_leaves_the_column_empty(
        browser, provider, admin):
    provider.issue_refresh_tokens = False
    user = signed_in(browser, provider, admin)
    assert [row.refresh_token for row in oidc_rows(user.id)] == [None]


def test_the_sealed_value_is_bound_to_the_session_secret(app, monkeypatch):
    sealed = coa_delegation.seal("refresh-abc")
    assert coa_delegation.unseal(sealed) == "refresh-abc"
    monkeypatch.setenv("LAUNCHPAD_SESSION_SECRET", "another-session-secret")
    get_settings.cache_clear()
    auth.reset_session_secret_cache()
    assert coa_delegation.unseal(sealed) is None
    assert coa_delegation.seal(None) is None and coa_delegation.unseal(None) is None


# ─── one token per turn, sealed into the turn's principal token ────────────────


def test_a_users_turn_carries_their_token_sealed_and_the_caller_reference(
        browser, provider, admin, data, carrier_on, attached):
    user = signed_in(browser, provider, admin)
    agent = make_agent()
    result = turn(agent, principal_of(user))
    assert result["session_id"] == SESSION
    assert len(data.calls) == 1
    # the Runtime request: the principal token (and the id its renewals name), nothing else
    launchpad = data.payloads()[0]["launchpad"]
    assert set(launchpad) == {"principal", "turn"} and data.coa() is None
    meta = at_gateway(data, agent, attached, carrier_on)
    caller = meta["coa/caller-ref"]
    assert set(caller) == {"agentId", "sessionId", "turn", "userSub", "entry"}
    assert caller["entry"] == "console"   # contract §4: which entrance, display only
    assert caller["agentId"] == agent.id
    # the conversation as the user knows it — never the derived per-principal runtime session
    assert caller["sessionId"] == SESSION
    assert data.calls[0]["runtimeSessionId"].startswith("lpp-")
    assert len(caller["turn"]) == 32 and caller["turn"].isalnum()
    assert caller["userSub"] == ADA["sub"]
    token = meta["coa/user-token"]
    claims = claims_of(provider, token)
    assert claims["sub"] == ADA["sub"] and claims["email"] == ADA["email"]
    assert claims["azp"] == CLIENT_ID and claims["exp"] - claims["iat"] == 900
    # the grant: the confidential client's refresh grant, one call
    assert len(provider.refreshes) == 1
    form = provider.refreshes[0]
    assert form["grant_type"] == "refresh_token" and form["client_id"] == CLIENT_ID
    assert form["client_secret"] == provider.client_secret
    assert form["scope"] == "openid email profile"  # the sign-in's own scopes, named
    assert claims["aud"] == oidc_fakes.DELEGATED_AUDIENCE  # that audience and no other
    # the runtime was handed neither the token nor its signature
    sent = json.dumps(data.payloads()[0])
    assert token not in sent and token.split(".")[2] not in sent


def test_every_turn_fetches_a_fresh_token_and_renews_the_refresh_token(
        browser, provider, admin, data, carrier_on, attached):
    """A turn never starts on a partly used token: each one trades the refresh token again,
    and the refresh token the provider hands back replaces the stored one."""
    user = signed_in(browser, provider, admin)
    agent = make_agent()
    first_refresh = coa_delegation.unseal(oidc_rows(user.id)[0].refresh_token)
    for _ in range(3):
        turn(agent, principal_of(user))
    assert len(provider.refreshes) == 3 and len(data.calls) == 3
    seen = [at_gateway(data, agent, attached, carrier_on, i) for i in range(3)]
    tokens = [meta["coa/user-token"] for meta in seen]
    assert len(set(tokens)) == 3 and tokens == provider.access_tokens
    assert len({meta["coa/caller-ref"]["turn"] for meta in seen}) == 3
    now = int(time.time())
    for token in tokens:  # the whole lifetime is ahead of the turn that carries it
        assert claims_of(provider, token)["exp"] - now >= 895
    used = [form["refresh_token"] for form in provider.refreshes]
    assert used[0] == first_refresh and len(set(used)) == 3  # renewed every time
    assert coa_delegation.unseal(oidc_rows(user.id)[0].refresh_token) not in used


def test_a_turn_late_in_the_previous_tokens_life_still_gets_a_whole_new_one(
        browser, provider, admin, data, carrier_on, attached, monkeypatch):
    user = signed_in(browser, provider, admin)
    agent = make_agent()
    turn(agent, principal_of(user))
    first = claims_of(provider, at_gateway(data, agent, attached, carrier_on)["coa/user-token"])
    later = time.time() + 840  # fourteen minutes on: one minute before the first expires
    monkeypatch.setattr(oidc_fakes.time, "time", lambda: later)
    turn(agent, principal_of(user))
    assert len(provider.access_tokens) == 2
    second = jwt.decode(provider.access_tokens[-1], options={"verify_signature": False})
    assert second["iat"] >= first["iat"] + 840 and second["exp"] == second["iat"] + 900
    assert second["exp"] > first["exp"]


def test_the_streaming_entrance_carries_it_too(browser, provider, admin, carrier_on, attached,
                                                monkeypatch):
    from app.services import invoke as invoke_service

    seen: list[dict] = []
    monkeypatch.setattr(invoke_service, "data_client", lambda _ws=None: object())
    monkeypatch.setattr(rt, "stream_runtime_events",
                        lambda _c, _arn, _p, **kw: seen.append(kw) or iter(()))
    user = signed_in(browser, provider, admin)
    agent = make_agent()
    list(invoke_service.invoke_agent_events(agent, "hi", session_id=SESSION,
                                            principal=principal_of(user), workspace=WS,
                                            actor_id="default"))
    launchpad = seen[0]["launchpad_meta"]
    assert "coa" not in launchpad
    out = Interceptor(attached, carrier_on, agent).call(launchpad["principal"])
    meta = out["transformedGatewayRequest"]["body"]["params"]["_meta"]
    assert claims_of(provider, meta["coa/user-token"])["sub"] == ADA["sub"]
    assert meta["coa/caller-ref"]["userSub"] == ADA["sub"]
    assert meta["coa/caller-ref"]["sessionId"] == SESSION
    assert meta["coa/user-token"] not in json.dumps(launchpad)


def test_two_users_in_one_conversation_each_carry_their_own_token(
        app, provider, admin, data, carrier_on, attached):
    with console(app) as one, console(app) as two:
        ada = signed_in(one, provider, admin, ADA)
        bob = signed_in(two, provider, admin, BOB)
    agent = make_agent()
    turn(agent, principal_of(ada))
    turn(agent, principal_of(bob))
    first = at_gateway(data, agent, attached, carrier_on, 0)
    second = at_gateway(data, agent, attached, carrier_on, 1)
    assert claims_of(provider, first["coa/user-token"])["sub"] == \
        first["coa/caller-ref"]["userSub"] == "sub-ada"
    assert claims_of(provider, second["coa/user-token"])["sub"] == \
        second["coa/caller-ref"]["userSub"] == "sub-bob"
    # and each ran in a runtime session of its own
    assert data.calls[0]["runtimeSessionId"] != data.calls[1]["runtimeSessionId"]


# ─── the provider turns the user away: never the service identity instead ──────


def _refused(agent, principal) -> AppError:
    with pytest.raises(AppError) as refused:
        turn(agent, principal)
    return refused.value


def test_a_disabled_user_gets_no_token_on_the_next_turn_and_the_turn_is_refused(
        browser, provider, admin, data, carrier_on, attached, monkeypatch):
    checked: list[str] = []
    monkeypatch.setattr(idp_directory, "reconcile_in_background",
                        lambda user_id, settings=None: checked.append(user_id) or True)
    user = signed_in(browser, provider, admin)
    agent = make_agent()
    turn(agent, principal_of(user))
    assert live(browser)
    provider.disabled.add(ADA["sub"])

    error = _refused(agent, principal_of(user))
    assert (error.code, error.status_code) == ("auth.sign_in_again", 401)
    assert len(data.calls) == 1  # the refused turn never reached the Runtime
    assert len(provider.access_tokens) == 1
    # the console session is over (as after the provider's logout notification) and the
    # directory is asked about the person at once
    assert not live(browser)
    assert oidc_rows(user.id) == [] and checked == [user.id]


def test_a_user_whose_every_provider_session_ended_is_refused_the_same_way(
        browser, provider, admin, data, carrier_on, attached):
    user = signed_in(browser, provider, admin)
    provider.ended.add(ADA["sid"])
    assert _refused(make_agent(), principal_of(user)).code == "auth.sign_in_again"
    assert data.calls == [] and not live(browser)


def test_one_ended_provider_session_does_not_cost_the_other_sign_in(
        app, provider, admin, data, carrier_on, attached):
    with console(app) as laptop, console(app) as phone:
        user = signed_in(laptop, provider, admin, ADA)
        signed_in(phone, provider, admin, {**ADA, "sid": "sid-phone"})
        provider.ended.add("sid-phone")  # the newer sign-in's provider session is over
        agent = make_agent()
        turn(agent, principal_of(user))
        token = at_gateway(data, agent, attached, carrier_on)["coa/user-token"]
        assert claims_of(provider, token)["sid"] == ADA["sid"]
        rows = oidc_rows(user.id)
        assert [bool(row.refresh_token) for row in rows] == [True, False]
        assert live(laptop)


def test_an_account_without_a_usable_refresh_token_is_asked_to_sign_in_again(
        browser, provider, admin, data, carrier_on, attached, monkeypatch):
    user = signed_in(browser, provider, admin)
    monkeypatch.setenv("LAUNCHPAD_SESSION_SECRET", "rotated-session-secret")
    get_settings.cache_clear()
    auth.reset_session_secret_cache()
    monkeypatch.setattr(get_settings(), "policy_gateway_interceptor", True)
    assert _refused(make_agent(), principal_of(user)).code == "auth.sign_in_again"
    assert data.calls == [] and provider.refreshes == []


def test_a_token_of_somebody_else_is_never_sealed(
        browser, provider, admin, data, carrier_on, attached, monkeypatch):
    user = signed_in(browser, provider, admin)
    monkeypatch.setattr(provider, "access_token",
                        lambda **identity: oidc_fakes.FakeProvider.access_token(
                            provider, **{**identity, "sub": "sub-mallory"}))
    assert _refused(make_agent(), principal_of(user)).code == "auth.sign_in_again"
    assert data.calls == []


def test_an_optional_scope_of_another_use_never_widens_the_agents_token(
        browser, provider, admin, data, carrier_on, attached):
    """Another use of the same sign-in (a token for COA's public entry, say) gets its
    audience through an optional client scope. The turn's refresh names its own scopes, so
    the token sealed for an Agent's turn is still good for COA's dedicated service only."""
    provider.scope_audiences = {"coa-console-audience": "coa-console"}
    user = signed_in(browser, provider, admin)
    agent = make_agent()
    turn(agent, principal_of(user))
    token = at_gateway(data, agent, attached, carrier_on)["coa/user-token"]
    assert claims_of(provider, token)["aud"] == oidc_fakes.DELEGATED_AUDIENCE
    # the same refresh token, asked without a scope, would have carried both
    widened = coa_delegation.oidc.refresh_access_token(
        get_settings(), coa_delegation.unseal(oidc_rows(user.id)[0].refresh_token))
    assert set(jwt.decode(widened.access_token, options={"verify_signature": False})["aud"]) == {
        oidc_fakes.DELEGATED_AUDIENCE, "coa-console"}


@pytest.mark.parametrize("audience", [
    ["coa-mcp-delegated", "coa-web"],  # the public entry would accept it too
    ["coa-mcp-delegated", "account"], "coa-web", [], None,
])
def test_a_token_for_any_other_audience_is_never_sealed(
        browser, provider, admin, data, carrier_on, attached, monkeypatch, audience):
    user = signed_in(browser, provider, admin)
    issue = oidc_fakes.FakeProvider.access_token
    monkeypatch.setattr(provider, "access_token", lambda **identity: issue(
        provider, **{**identity, "aud": audience}, drop=("aud",) if audience is None else ()))
    error = _refused(make_agent(), principal_of(user))
    assert (error.code, error.status_code) == ("coa.delegation_misconfigured", 503)
    assert data.calls == []
    assert live(browser) and oidc_rows(user.id)[0].refresh_token  # not the user's doing


# ─── no token, and why (contract §4 `noUserReason`) ────────────────────────────


def test_an_unreachable_provider_is_a_turn_without_a_token_not_a_refusal(
        browser, provider, admin, data, carrier_on, attached):
    user = signed_in(browser, provider, admin)
    provider.down = True
    turn(make_agent(), principal_of(user))
    assert data.coa() is None and why_of(data) == "token_unavailable"
    provider.down = False
    assert live(browser)  # the session is untouched
    assert oidc_rows(user.id)[0].refresh_token


@pytest.mark.parametrize("status", [500, 502, 503])
def test_a_5xx_from_the_provider_is_an_outage_too(browser, provider, admin, data, carrier_on,
                                                  attached, status):
    user = signed_in(browser, provider, admin)
    provider.refresh_status = status
    turn(make_agent(), principal_of(user))
    assert data.coa() is None and why_of(data) == "token_unavailable"


def test_a_provider_that_refuses_the_console_itself_fails_the_turn_loudly(
        browser, provider, admin, data, carrier_on, attached):
    user = signed_in(browser, provider, admin)
    provider.client_secret = "rotated-at-the-provider"
    error = _refused(make_agent(), principal_of(user))
    assert (error.code, error.status_code) == ("coa.delegation_misconfigured", 503)
    assert data.calls == []
    assert live(browser)  # not the user's doing
    assert oidc_rows(user.id)[0].refresh_token


@pytest.mark.parametrize("principal, reason", [
    (None, "system_task"),
    (Principal.system("eval"), "system_task"),
    (Principal.from_identity(BUILTIN_ADMIN), "builtin_admin"),
    (Principal(kind="agent", id="agt_peer"), "agent_to_agent"),
])
def test_a_call_without_a_user_says_why_and_asks_the_provider_nothing(
        app, provider, data, carrier_on, attached, principal, reason):
    agent = make_agent()
    delegation = coa_delegation.for_turn(agent, principal, session_id=SESSION,
                                         workspace=WS)
    assert delegation.token is None and delegation.reference() is None
    assert delegation.caller["noUserReason"] == reason and "userSub" not in delegation.caller
    assert delegation.caller["agentId"] == agent.id
    turn(agent, principal)
    assert data.coa() is None and provider.refreshes == []


@pytest.mark.parametrize("method", ["byoc"])
def test_a_runtime_the_platform_does_not_render_gets_no_user_token(
        browser, provider, admin, data, carrier_on, attached, method):
    user = signed_in(browser, provider, admin)
    turn(make_agent(method), principal_of(user))
    assert data.coa() is None and provider.refreshes == []
    assert why_of(data) == "unsupported_runtime"


def test_a_harness_without_the_principal_carrier_gets_no_user_token(
        browser, provider, admin, data, attached):
    """Without the carrier nothing takes the principal token to the Gateway, so no token
    is traded for a turn that could not use it."""
    user = signed_in(browser, provider, admin)
    agent = make_agent()
    delegation = coa_delegation.for_turn(agent, principal_of(user), session_id=SESSION,
                                         workspace=WS)
    assert delegation.caller["noUserReason"] == "unsupported_runtime"
    turn(agent, principal_of(user))
    assert data.payloads()[0].get("launchpad") is None and provider.refreshes == []


# ─── a gateway without its interceptor: nobody reads data, and the turn says why ───


def _without_interceptor(payload: dict, agent) -> dict:
    """The caller reference of a turn on a gateway without its interceptor — after
    checking that the Runtime request holds a reference and a reason and nothing else."""
    coa = payload["launchpad"]["coa"]
    assert set(coa) == {"tools", "gateway", "caller"}
    assert coa["tools"] == "coa___" and coa["gateway"] == GATEWAY_URL
    assert coa["caller"]["agentId"] == agent.id and "userSub" not in coa["caller"]
    return coa["caller"]


@pytest.mark.parametrize("method", ["harness", "zip_runtime", "byoc"])
def test_without_the_interceptor_no_token_is_traded_and_the_reference_says_so(
        browser, provider, admin, data, carrier_on, method):
    """The clear-token path is gone: on a gateway whose interceptor is not attached the hub
    asks the provider for nothing, whatever the agent's method — the Harness included."""
    user = signed_in(browser, provider, admin)
    agent = make_agent(method)
    turn(agent, principal_of(user))
    caller = _without_interceptor(data.payloads()[0], agent)
    assert set(caller) == {"agentId", "sessionId", "turn", "entry", "noUserReason"}
    assert caller["noUserReason"] == "interceptor_missing" and caller["entry"] == "console"
    assert provider.refreshes == [] and provider.access_tokens == []
    # the principal token states the same reason, should an interceptor read it after all
    assert why_of(data) == "interceptor_missing"


@pytest.mark.parametrize("principal, reason", [
    (None, "system_task"),
    (Principal.system("eval"), "system_task"),
    (Principal(kind="agent", id="agt_peer"), "agent_to_agent"),
    # what an administrator can change comes first: the built-in account reads no data
    # either way, and attaching the interceptor is what this environment is missing
    (Principal.from_identity(BUILTIN_ADMIN), "interceptor_missing"),
])
def test_without_the_interceptor_a_call_for_nobody_keeps_its_own_reason(
        app, provider, data, carrier_on, principal, reason):
    agent = make_agent()
    turn(agent, principal)
    assert _without_interceptor(data.payloads()[0], agent)["noUserReason"] == reason
    assert provider.refreshes == []


def test_a_detached_interceptor_stops_the_token_at_once(
        browser, provider, admin, data, carrier_on, attached):
    user = signed_in(browser, provider, admin)
    agent = make_agent()
    turn(agent, principal_of(user))
    assert len(provider.refreshes) == 1 and data.coa() is None
    with SessionLocal() as db:
        policy_gateway_state.record_detach(db, GW)
        db.commit()
    turn(agent, principal_of(user))
    assert _without_interceptor(data.payloads()[1], agent)["noUserReason"] == \
        "interceptor_missing"
    assert len(provider.refreshes) == 1  # nothing was traded for the second turn
    for token in provider.access_tokens:
        assert token not in json.dumps(data.payloads()[1])


def test_a_delegation_cannot_hold_a_token_without_a_gateway_to_seal_it_for():
    """Structural: the object that carries a turn's COA identity is not built with a token
    unless there is an interceptor to seal it for — nothing downstream could leak one."""
    with pytest.raises(ValueError):
        coa_delegation.Delegation(caller={}, tools="coa___", gateway=GATEWAY_URL,
                                  token="t.o.k")
    bare = coa_delegation.Delegation(caller={"noUserReason": "interceptor_missing"},
                                     tools="coa___", gateway=GATEWAY_URL)
    assert bare.token is None and set(bare.reference()) == {"tools", "gateway", "caller"}
    assert set(bare.meta()) == {"coa/caller-ref"}


# ─── nothing at all where COA cannot be reached ────────────────────────────────


@pytest.mark.parametrize("tools", [[], [HR_REF], [{"type": "builtin", "name": "coa"}],
                                   [{"type": "mcp", "name": "coa", "config": {}}]])
@pytest.mark.parametrize("gateway_state", ["attached", "bare"])
def test_an_agent_without_a_coa_tool_carries_nothing(
        browser, provider, admin, data, carrier_on, s3, tools, gateway_state, request):
    if gateway_state == "attached":
        request.getfixturevalue("attached")
    user = signed_in(browser, provider, admin)
    turn(make_agent(tools=tools), principal_of(user))
    assert data.coa() is None and provider.refreshes == []
    assert "coa" not in codec.decode_unverified(principal_token_of(data))[1]


@pytest.mark.parametrize("ref, declares", [
    ({"type": "gateway", "name": "coa", "config": {}}, True),  # the target as a whole
    ({"type": "gateway", "name": "coa", "config": {"tools": ["coa___query"]}}, True),
    ({"type": "gateway", "name": "any", "config": {"tools": ["coa___*"]}}, True),
    ({"type": "gateway", "name": "any", "config": {"tools": ["*"]}}, True),
    ({"type": "gateway", "name": "coax", "config": {}}, False),
    ({"type": "gateway", "name": "hr", "config": {"tools": ["hr___coa___query"]}}, False),
    ({"type": "gateway", "name": "coa", "config": {"tools": ["hr___list"]}}, False),
])
def test_which_specs_reach_the_coa_target(app, ref, declares):
    assert coa_delegation.declares_coa_tools({"tools": [ref]}) is declares


def test_without_a_coa_target_nothing_is_fetched_or_carried(
        browser, provider, admin, data, carrier_on, attached, monkeypatch):
    user = signed_in(browser, provider, admin)
    monkeypatch.setattr(get_settings(), "coa_gateway_target", "")
    turn(make_agent(), principal_of(user))
    assert data.coa() is None and provider.refreshes == []
    assert "coa" not in codec.decode_unverified(principal_token_of(data))[1]


def test_the_target_name_is_the_deployments(browser, provider, admin, data, carrier_on,
                                            monkeypatch):
    user = signed_in(browser, provider, admin)
    monkeypatch.setattr(get_settings(), "coa_gateway_target", "coa-data")
    ref = {"type": "gateway", "name": "coa-data", "config": {}}
    turn(make_agent(tools=[ref]), principal_of(user))
    assert data.coa()["tools"] == "coa-data___"
    turn(make_agent(name="old"), principal_of(user))  # declares `coa___…`: not the target
    assert data.coa() is None


@pytest.mark.parametrize("value", ["coa target", "-coa", "coa___x", "a" * 101])
def test_a_target_name_that_is_not_one_stops_the_start(value):
    from pydantic import ValidationError

    from app.core.config import Settings

    with pytest.raises(ValidationError):
        Settings(env_name="t1", coa_gateway_target=value)


# ─── the console's own call of a COA tool ("try a tool") ───────────────────────
# (on a gateway with its interceptor: test_sealed_turn.py)


class _Response:
    status_code = 200
    headers = {"content-type": "application/json"}
    text = '{"jsonrpc": "2.0", "id": 1, "result": {"content": [], "tools": []}}'

    def raise_for_status(self) -> None:
        return None


@pytest.fixture
def gateway(monkeypatch):
    sent: list[dict] = []
    monkeypatch.setattr(mcp_client, "_signed_headers", lambda _ws, _body, extra: dict(extra))
    monkeypatch.setattr(mcp_client.httpx, "post",
                        lambda _url, content, **_kw: sent.append(json.loads(content))
                        or _Response())
    return sent


def test_trying_a_coa_tool_without_the_interceptor_sends_the_reason_and_no_token(
        browser, provider, admin, gateway):
    user = signed_in(browser, provider, admin)
    mcp_client.tools_call(WS, "coa___list_metrics", {}, principal=principal_of(user))
    meta = gateway[0]["params"]["_meta"]
    assert "coa/user-token" not in meta and provider.refreshes == []
    reference = meta["coa/caller-ref"]
    assert set(reference) == {"agentId", "turn", "entry", "noUserReason"}
    assert reference["agentId"] == "hub" and reference["noUserReason"] == "interceptor_missing"
    assert gateway[0]["params"]["arguments"] == {}  # never a tool argument


def test_trying_any_other_tool_carries_nothing_of_it(browser, provider, admin, gateway):
    user = signed_in(browser, provider, admin)
    mcp_client.tools_call(WS, "hr-database___list_employees", {}, principal=principal_of(user))
    mcp_client.tools_list(WS, principal=principal_of(user))
    assert all("_meta" not in (call.get("params") or {}) for call in gateway)
    assert provider.refreshes == []


def test_the_builtin_administrator_tries_a_coa_tool_without_a_token(app, provider, gateway):
    mcp_client.tools_call(WS, "coa___list_metrics", {},
                          principal=Principal.from_identity(BUILTIN_ADMIN))
    meta = gateway[0]["params"]["_meta"]
    assert "coa/user-token" not in meta
    assert meta["coa/caller-ref"]["noUserReason"] == "interceptor_missing"
