"""A turn that outlives its 15-minute credential: the hub's principal token, in which the
user's COA token rides sealed (docs/cn/interfaces/coa-delegation.md and
docs/cn/interfaces/policy-principal-contracts.md I1). The runtime cannot ask the hub for
anything, so while the turn's Runtime call is open the hub obtains the next principal token
before the carried one expires — sealing into it a COA token traded then — and invokes the
SAME runtime session with the renewal (``services/turn_credentials.py``); the carrier swaps
it into the running turn it names and never starts a turn for that request. A renewal never
carries a token of the user by itself."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import threading
import time

import jwt
import pytest

from app.core.config import get_settings
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.models.ledger import User
from app.policy.contracts import codec
from app.services import idp_directory, principal_mint, turn_credentials
from app.services import invoke as invoke_service
from app.services.agentcore import runtime as rt
from app.services.policy_entities import Principal
from tests import oidc_fakes
from tests.coa_delegation.conftest import (
    ADA,
    GATEWAY_URL,
    HR_REF,
    SESSION,
    WS,
    Body,
    Interceptor,
    make_agent,
    oidc_rows,
    principal_of,
    signed_in,
    synthetic_jwt,
)
from tests.coa_delegation.test_carrier import bundle_of
from tests.oidc_fakes import ISSUER
from tests.policy_principal.test_principal_token import KEY_ID

TOKEN_KEY, CALLER_KEY, PRINCIPAL_KEY = "coa/user-token", "coa/caller-ref", "launchpad/principal"
BUILTIN_ADMIN = type("I", (), {"username": "operator", "role": "admin", "user_id": None})()


# ─── the hub: renew before expiry, deliver into the running session ────────────


class LongTurnPlane:
    """``InvokeAgentRuntime``: the turn's call stays open until the test lets it end; every
    other call into the session (a renewal) is answered as the carrier answers."""

    def __init__(self) -> None:
        self.turns: list[dict] = []
        self.updates: list[dict] = []
        self.arrived = threading.Event()  # set on every renewal that reaches the runtime
        self.end = threading.Event()
        self.take = True  # what the carrier says about a renewal
        self.fail_updates = 0  # this many renewals fail on the wire first

    def invoke_agent_runtime(self, **kwargs):
        payload = json.loads(kwargs["payload"])
        if "renew" in (payload.get("launchpad") or {}):
            self.updates.append({**kwargs, "payload": payload})
            self.arrived.set()
            if self.fail_updates:
                self.fail_updates -= 1
                raise ConnectionError("the runtime did not answer")
            answer = json.dumps({"launchpad_renewed": self.take}).encode()
            return {"response": Body(b"data: " + answer + b"\n\n"),
                    "contentType": "text/event-stream"}
        self.turns.append({**kwargs, "payload": payload})
        assert self.end.wait(20), "the test never ended the turn"
        return {"response": Body(b'{"result": "ok"}'), "contentType": "application/json"}

    def renewals(self) -> list[dict]:
        return [update["payload"]["launchpad"]["renew"] for update in self.updates]

    def wait_for(self, count: int, timeout: float = 10.0) -> None:
        deadline = time.monotonic() + timeout
        while len(self.updates) < count:
            assert time.monotonic() < deadline, f"{len(self.updates)} of {count} renewals"
            self.arrived.wait(0.05)
            self.arrived.clear()


@pytest.fixture
def plane(monkeypatch) -> LongTurnPlane:
    data = LongTurnPlane()
    monkeypatch.setattr(invoke_service, "data_client", lambda _ws=None: data)
    return data


@pytest.fixture
def soon(monkeypatch):
    """Credentials are renewed a few hundredths of a second into their life, retries
    likewise, and a signing failure is forgotten as quickly."""
    monkeypatch.setattr(turn_credentials, "renew_after", lambda _expires_in: 0.05)
    monkeypatch.setattr(turn_credentials, "RENEW_RETRY_S", 0.05)
    monkeypatch.setattr(principal_mint, "KEY_FAILURE_TTL_S", 0.05)


def long_turn(agent, principal, plane: LongTurnPlane, **kwargs) -> threading.Thread:
    """The turn on a thread of its own; returns once its Runtime call is open."""
    box: dict = {}

    def run() -> None:
        try:
            box["result"] = invoke_service.invoke_agent_text(
                agent, "hi", session_id=SESSION, principal=principal, workspace=WS,
                **{"actor_id": "default", **kwargs})
        except BaseException as exc:  # noqa: BLE001 — handed to the test
            box["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.box = box  # type: ignore[attr-defined]
    thread.start()
    deadline = time.monotonic() + 10
    while not plane.turns and thread.is_alive():
        assert time.monotonic() < deadline
        time.sleep(0.01)
    assert plane.turns, box.get("error")
    return thread


def finish(thread: threading.Thread, plane: LongTurnPlane) -> dict:
    plane.end.set()
    thread.join(10)
    assert not thread.is_alive()
    assert "error" not in thread.box, thread.box.get("error")  # type: ignore[attr-defined]
    return thread.box["result"]  # type: ignore[attr-defined]


def quiet(plane: LongTurnPlane, seconds: float = 0.3) -> int:
    """How many renewals arrive in ``seconds`` from now."""
    before = len(plane.updates)
    time.sleep(seconds)
    return len(plane.updates) - before


def principal_claims(signer, token: str, agent_id: str) -> dict:
    """The principal token as the Gateway interceptor verifies it."""
    return codec.verify_token(token, {KEY_ID: signer.public_key}, now=time.time(),
                              workspace_id=DEFAULT_WORKSPACE_ID, env="t1",
                              agent_id=agent_id).claims


def user_token_at_gateway(gate: Interceptor, principal_token: str) -> str:
    """``coa/user-token`` as the gateway's interceptor writes it for this principal token."""
    out = gate.call(principal_token)
    assert "transformedGatewayRequest" in out, out
    return out["transformedGatewayRequest"]["body"]["params"]["_meta"][TOKEN_KEY]


def stated(principal_token: str) -> dict:
    """The ``coa`` claim of a principal token: sealed (``v``) or the reason (``why``)."""
    return codec.decode_unverified(principal_token)[1].get("coa") or {}


def test_when_the_schedule_says_to_renew():
    assert turn_credentials.renew_after(900) == 720  # three minutes before a 15-minute end
    assert turn_credentials.renew_after(300) == 200  # a third of the life when that is less
    assert turn_credentials.renew_after(60) == 40
    assert 0 < turn_credentials.renew_after(0) < 3  # never a busy loop


def test_a_running_turn_is_handed_a_fresh_principal_token_that_seals_a_fresh_user_token(
        browser, provider, admin, plane, carrier_on, attached, soon, signer):
    user = signed_in(browser, provider, admin)
    agent = make_agent()
    thread = long_turn(agent, principal_of(user), plane)
    plane.wait_for(1)
    turn, update = plane.turns[0], plane.updates[0]
    first = turn["payload"]["launchpad"]
    renewal = update["payload"]["launchpad"]["renew"]
    # into the SAME runtime session, on the same endpoint, as the same workload user
    assert update["runtimeSessionId"] == turn["runtimeSessionId"]
    assert update["agentRuntimeArn"] == turn["agentRuntimeArn"]
    assert update.get("runtimeUserId") == turn.get("runtimeUserId")
    # it names the running turn by the id that turn's own request carried — and carries
    # ONE credential: no key for a user token exists any more
    assert set(renewal) == {"turn", "principal"}
    assert renewal["turn"] == first["turn"]
    assert set(first) == {"turn", "principal"}
    # the user's token inside it: a NEW one of the same user, same audience
    gate = Interceptor(attached, carrier_on, agent)
    old_user = user_token_at_gateway(gate, first["principal"])
    new_user = user_token_at_gateway(gate, renewal["principal"])
    assert new_user != old_user and provider.access_tokens[:2] == [old_user, new_user]
    claims = jwt.decode(new_user, provider.key.public_key(), algorithms=["RS256"],
                        audience=oidc_fakes.DELEGATED_AUDIENCE, issuer=ISSUER)
    assert claims["sub"] == ADA["sub"] and claims["exp"] - claims["iat"] == 900
    # the principal token: the same token again with a later window (same policy session)
    before = principal_claims(signer, first["principal"], agent.id)
    after = principal_claims(signer, renewal["principal"], agent.id)
    assert renewal["principal"] != first["principal"]
    for name in set(before) - {"jti", "iat", "exp", "coa"}:
        assert after[name] == before[name], name
    assert after["sst"] == before["iat"] and after["jti"] != before["jti"]
    assert after["exp"] - after["iat"] == before["exp"] - before["iat"] == 900
    assert after["coa"]["ref"] == before["coa"]["ref"] and after["coa"]["v"] != before["coa"]["v"]
    # nothing else rides on a renewal: no prompt, no reference — and nowhere in either
    # request is the user's token, or its signature, in the clear
    assert update["payload"]["prompt"] == ""
    assert set(update["payload"]["launchpad"]) == {"renew"}
    for request, token in ((turn, old_user), (update, new_user)):
        sent = json.dumps(request["payload"])
        assert token not in sent and token.split(".")[2] not in sent
    assert finish(thread, plane)["session_id"] == SESSION


def test_a_turn_is_renewed_as_often_as_it_needs_and_not_after_it_ended(
        browser, provider, admin, plane, carrier_on, attached, soon, signer):
    user = signed_in(browser, provider, admin)
    agent = make_agent()
    thread = long_turn(agent, principal_of(user), plane)
    plane.wait_for(3)
    renewals = plane.renewals()[:3]
    assert len({r["principal"] for r in renewals}) == 3
    assert len({stated(r["principal"])["v"] for r in renewals}) == 3  # a trade each time
    started = principal_claims(signer, plane.turns[0]["payload"]["launchpad"]["principal"],
                               agent.id)["iat"]
    # every renewal still says when the turn's FIRST token was issued
    starts = {principal_claims(signer, r["principal"], agent.id)["sst"] for r in renewals}
    assert starts == {started}
    assert len({r["turn"] for r in renewals}) == 1
    finish(thread, plane)
    assert quiet(plane) <= 1  # at most one that was already on its way
    assert quiet(plane) == 0
    assert len(plane.turns) == 1  # a renewal is never a turn


def test_the_streaming_entrance_renews_too(browser, provider, admin, carrier_on, attached,
                                           soon, monkeypatch):
    updates: list[dict] = []
    arrived = threading.Event()

    def stream(_client, _arn, _prompt, **_kw):
        yield {"event": "delta", "data": {"text": "working"}}
        assert arrived.wait(10)
        yield {"event": "delta", "data": {"text": " done"}}

    def update(_client, arn, session_id, launchpad_meta, **kw):
        updates.append({"arn": arn, "session": session_id, "meta": launchpad_meta, **kw})
        arrived.set()
        return [{"launchpad_renewed": True}]

    monkeypatch.setattr(invoke_service, "data_client", lambda _ws=None: object())
    monkeypatch.setattr(rt, "stream_runtime_events", stream)
    monkeypatch.setattr(rt, "send_turn_update", update)
    user = signed_in(browser, provider, admin)
    events = list(invoke_service.invoke_agent_events(
        make_agent(), "hi", session_id=SESSION, principal=principal_of(user),
        workspace=WS, actor_id="default"))
    assert [e["data"]["text"] for e in events] == ["working", " done"]
    assert updates and updates[0]["session"].startswith("lpp-")
    assert set(updates[0]["meta"]["renew"]) == {"turn", "principal"}
    assert "v" in stated(updates[0]["meta"]["renew"]["principal"])


# ─── which turn is renewed, and what its renewed token says ────────────────────


@pytest.mark.parametrize("who", ["builtin_admin", "nobody"])
def test_a_turn_without_a_user_is_handed_a_principal_token_that_seals_nothing(
        app, provider, plane, carrier_on, attached, soon, who):
    principal = {"builtin_admin": lambda: Principal.from_identity(BUILTIN_ADMIN),
                 "nobody": lambda: None}[who]()
    thread = long_turn(make_agent(), principal, plane)
    plane.wait_for(2)
    assert all(set(renewal) == {"turn", "principal"} for renewal in plane.renewals())
    assert all("v" not in stated(renewal["principal"]) for renewal in plane.renewals())
    assert provider.refreshes == []
    finish(thread, plane)


def test_an_agent_without_coa_tools_gets_its_principal_token_renewed(
        browser, provider, admin, plane, carrier_on, attached, soon):
    """The policy interceptor governs every Gateway tool, not COA's alone."""
    user = signed_in(browser, provider, admin)
    thread = long_turn(make_agent(tools=[HR_REF]), principal_of(user), plane)
    plane.wait_for(1)
    assert set(plane.renewals()[0]) == {"turn", "principal"}
    assert stated(plane.renewals()[0]["principal"]) == {}
    assert "coa" not in plane.turns[0]["payload"]["launchpad"] and provider.refreshes == []
    finish(thread, plane)


def test_the_plain_strands_template_is_renewed_the_same_way(
        browser, provider, admin, plane, carrier_on, attached, soon):
    user = signed_in(browser, provider, admin)
    agent = make_agent("zip_runtime")
    thread = long_turn(agent, principal_of(user), plane)
    plane.wait_for(1)
    assert set(plane.renewals()[0]) == {"turn", "principal"}
    gate = Interceptor(attached, carrier_on, agent)
    assert user_token_at_gateway(gate, plane.renewals()[0]["principal"]) == \
        provider.access_tokens[1]
    finish(thread, plane)


@pytest.mark.parametrize("method", ["harness", "zip_runtime"])
def test_without_the_interceptor_a_renewal_trades_nothing_and_keeps_the_reason(
        browser, provider, admin, plane, carrier_on, s3, soon, method):
    """A gateway without its interceptor: the principal token is renewed for the policy
    session's sake, states the reason again, and the provider is never asked."""
    user = signed_in(browser, provider, admin)
    thread = long_turn(make_agent(method), principal_of(user), plane)
    plane.wait_for(2)
    first = plane.turns[0]["payload"]["launchpad"]
    assert first["coa"]["caller"]["noUserReason"] == "interceptor_missing"
    assert "token" not in first["coa"]
    for renewal in plane.renewals()[:2]:
        assert set(renewal) == {"turn", "principal"}
        assert stated(renewal["principal"]) == {"why": "interceptor_missing"}
    assert provider.refreshes == [] and provider.access_tokens == []
    finish(thread, plane)


@pytest.mark.parametrize("method, tools", [("byoc", None), ("harness", [])])
def test_a_runtime_that_cannot_take_a_renewal_is_sent_none(
        browser, provider, admin, plane, carrier_on, attached, soon, method, tools):
    user = signed_in(browser, provider, admin)
    thread = long_turn(make_agent(method, tools=tools), principal_of(user), plane)
    assert quiet(plane) == 0
    assert "turn" not in (plane.turns[0]["payload"].get("launchpad") or {})
    finish(thread, plane)


def test_with_the_carrier_off_nothing_is_carried_and_nothing_renewed(
        browser, provider, admin, plane, soon):
    user = signed_in(browser, provider, admin)
    thread = long_turn(make_agent(tools=[HR_REF]), principal_of(user), plane)
    assert quiet(plane) == 0 and "launchpad" not in plane.turns[0]["payload"]
    finish(thread, plane)


# ─── what can go wrong in the middle of a turn ─────────────────────────────────


def test_a_provider_outage_renews_the_principal_token_without_a_user_token(
        browser, provider, admin, plane, carrier_on, attached, soon):
    """The policy half does not wait for the identity provider: the renewed token says why
    it seals nothing — never the old sealed value again — and seals again once the provider
    answers."""
    user = signed_in(browser, provider, admin)
    thread = long_turn(make_agent(), principal_of(user), plane)
    provider.down = True
    quiet(plane, 0.1)  # one with a sealed token may have been on its way
    seen = len(plane.updates)
    plane.wait_for(seen + 2)
    assert all(stated(r["principal"]) == {"why": "token_unavailable"}
               for r in plane.renewals()[seen:seen + 2])
    provider.down = False
    seen = len(plane.updates)
    deadline = time.monotonic() + 10
    while not any("v" in stated(r["principal"]) for r in plane.renewals()[seen:]):
        assert time.monotonic() < deadline
        time.sleep(0.02)
    finish(thread, plane)


def test_a_signing_outage_delays_the_renewal_and_trades_no_token_for_nothing(
        browser, provider, admin, plane, carrier_on, attached, soon, monkeypatch):
    user = signed_in(browser, provider, admin)
    thread = long_turn(make_agent(), principal_of(user), plane)
    sign = carrier_on.sign
    monkeypatch.setattr(carrier_on, "sign", lambda **_kw: (_ for _ in ()).throw(
        ConnectionError("kms unreachable")))
    quiet(plane, 0.1)  # one may have been on its way
    assert quiet(plane) == 0  # without a signature there is nothing to deliver
    monkeypatch.setattr(carrier_on, "sign", sign)
    seen = len(plane.updates)
    deadline = time.monotonic() + 10
    while not plane.renewals()[seen:]:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    assert "v" in stated(plane.renewals()[seen]["principal"])
    finish(thread, plane)


def test_a_renewal_the_runtime_did_not_answer_is_sent_again(
        browser, provider, admin, plane, carrier_on, attached, soon):
    user = signed_in(browser, provider, admin)
    plane.fail_updates = 2
    thread = long_turn(make_agent(), principal_of(user), plane)
    plane.wait_for(3)
    assert all(set(renewal) == {"turn", "principal"} for renewal in plane.renewals()[:3])
    finish(thread, plane)


def test_only_the_runtimes_own_answer_counts_as_taken(
        browser, provider, admin, plane, carrier_on, attached, soon, caplog):
    """A runtime that answers the renewal without having swapped anything (another turn is
    running there, or none): the hub does not believe it was delivered and tries again."""
    caplog.set_level(logging.INFO, logger="launchpad.turn_credentials")
    user = signed_in(browser, provider, admin)
    plane.take = False
    thread = long_turn(make_agent(), principal_of(user), plane)
    plane.wait_for(2)
    said = "\n".join(record.getMessage() for record in caplog.records)
    assert "did not take the renewed principal token" in said
    assert "carries a renewed" not in said
    plane.take = True
    deadline = time.monotonic() + 10
    while "carries a renewed principal token" not in "\n".join(
            record.getMessage() for record in caplog.records):
        assert time.monotonic() < deadline
        time.sleep(0.02)
    finish(thread, plane)


def test_a_user_the_provider_turns_away_mid_turn_gets_no_renewal_and_is_signed_out(
        browser, provider, admin, plane, carrier_on, attached, monkeypatch):
    checked: list[str] = []
    monkeypatch.setattr(idp_directory, "reconcile_in_background",
                        lambda user_id, settings=None: checked.append(user_id) or True)
    monkeypatch.setattr(turn_credentials, "renew_after", lambda _expires_in: 0.2)
    user = signed_in(browser, provider, admin)
    thread = long_turn(make_agent(), principal_of(user), plane)
    provider.disabled.add(ADA["sub"])  # after the turn started, before its renewal
    deadline = time.monotonic() + 10
    while not checked:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    time.sleep(0.5)
    # the running turn keeps the token it has (COA cuts the sealed user token off itself):
    # no renewal is delivered for somebody the provider turned away
    assert plane.renewals() == [] and len(provider.access_tokens) == 1
    assert browser.get("/api/auth/status").json()["authenticated"] is False
    assert oidc_rows(user.id) == []
    finish(thread, plane)  # … and the turn itself is not torn down by the hub


@pytest.mark.parametrize("change", ["disabled", "role"])
def test_an_account_that_may_not_act_any_more_gets_no_principal_token_either(
        browser, provider, admin, plane, carrier_on, attached, soon, change):
    user = signed_in(browser, provider, admin)
    thread = long_turn(make_agent(tools=[HR_REF]), principal_of(user), plane)
    plane.wait_for(1)
    db = SessionLocal()
    try:
        row = db.get(User, user.id)
        if change == "disabled":
            row.status = "disabled"
        else:
            row.role = "admin"
        db.commit()
    finally:
        db.close()
    quiet(plane, 0.2)  # one may have been on its way
    assert quiet(plane) == 0
    finish(thread, plane)


def test_a_renewal_leaves_nothing_of_a_credential_in_the_log(
        browser, provider, admin, plane, carrier_on, attached, soon, caplog):
    caplog.set_level(logging.DEBUG)
    user = signed_in(browser, provider, admin)
    thread = long_turn(make_agent(), principal_of(user), plane)
    plane.wait_for(2)
    finish(thread, plane)
    logs = "\n".join(record.getMessage() for record in caplog.records)
    assert "carries a renewed principal token" in logs
    carried = provider.access_tokens + provider.refresh_tokens() + [
        r["principal"] for r in plane.renewals()] + [
        plane.turns[0]["payload"]["launchpad"]["principal"]]
    assert len(provider.access_tokens) >= 3  # the turn's and one per renewal
    for token in carried:
        assert token not in logs
        assert all(part not in logs for part in token.split(".")[1:])
    # … nor the sealed value a principal token holds
    for token in carried[-3:]:
        assert stated(token)["v"] not in logs


def test_the_switches_of_this_suite_are_the_deployments(app):
    assert get_settings().coa_gateway_target == "coa"


# ─── the runtime: a renewal is not a turn ──────────────────────────────────────


@pytest.fixture(params=("launchpad", "deepseek"))
def carrier(request) -> dict:
    from app.services import harness_convert as hc

    scope: dict = {}
    request.getfixturevalue("litellm_model")
    bundle = bundle_of(request.param)
    exec(compile(bundle.files[f"{hc.PRINCIPAL_MODULE_NAME}.py"], "carrier.py", "exec"), scope)  # noqa: S102
    return scope


from tests.coa_delegation.test_carrier import litellm_model  # noqa: E402, F401 — the fixture

# a token of the user, as a hub before 1.0.10 would have put it into a renewal
USER_TOKEN = synthetic_jwt("sub-ada", jti="user")
P_OLD = synthetic_jwt("hub", alg="ES256", psid="psid-1", jti="p-old")
P_NEW = synthetic_jwt("hub", alg="ES256", psid="psid-1", jti="p-new")
CALLER = {"agentId": "agt1", "sessionId": "s" * 40, "turn": "turn-1",
          "noUserReason": "interceptor_missing"}
PSID_HEADER = "x-amzn-bedrock-agentcore-policy-session-id"


def turn_payload(turn: str | None = "turn-1", principal: str | None = P_OLD,
                 coa: bool = True) -> dict:
    launchpad: dict = {}
    if coa:  # the reference a gateway without its interceptor is sent — never a token
        launchpad["coa"] = {"tools": "coa___", "gateway": GATEWAY_URL,
                            "caller": {**CALLER, "turn": turn or "turn-1"}}
    if principal:
        launchpad["principal"] = principal
    if turn:
        launchpad["turn"] = turn
    return {"prompt": "hi", "launchpad": launchpad}


def renewal(turn: str = "turn-1", **fresh: str) -> dict:
    return {"prompt": "", "launchpad": {"renew": {
        "turn": turn, **(fresh or {"principal": P_NEW})}}}


def signed(carrier: dict, name: str = "coa___query"):
    import httpx

    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": name, "arguments": {}}}
    request = httpx.Request("POST", GATEWAY_URL, content=json.dumps(message).encode())
    return carrier["_launchpad_with_principal"](request)


def meta(carrier: dict, name: str = "coa___query") -> dict:
    return (json.loads(signed(carrier, name).content).get("params") or {}).get("_meta") or {}


def drive(carrier: dict, payload: dict, body) -> list:
    async def run() -> list:
        return [e async for e in carrier["launchpad_principal_turn"](payload, body)]

    return asyncio.run(run())


async def never():
    raise AssertionError("a renewal must not run the entrypoint")
    yield  # pragma: no cover


def test_a_renewal_swaps_the_token_of_the_running_turn_and_starts_no_turn(carrier):
    carrier["launchpad_set_principal"](turn_payload())
    assert meta(carrier) == {PRINCIPAL_KEY: P_OLD, CALLER_KEY: CALLER}
    started: list = []

    async def entrypoint_body():
        started.append("the agent ran")
        yield "event"

    payload = renewal()
    assert drive(carrier, payload, entrypoint_body()) == [{"launchpad_renewed": True}]
    assert started == []  # the entrypoint's own work never began
    assert "renew" not in payload["launchpad"]
    assert P_NEW not in json.dumps(payload)
    # same turn, same caller reference — a new principal token
    assert meta(carrier) == {PRINCIPAL_KEY: P_NEW, CALLER_KEY: CALLER}
    # another target's call carries the fresh principal token and no reference
    assert meta(carrier, "hr-database___list") == {PRINCIPAL_KEY: P_NEW}
    assert signed(carrier).headers[PSID_HEADER] == "psid-1"


@pytest.mark.parametrize("fresh, taken", [
    ({"coa": USER_TOKEN}, False),  # a user token alone renews nothing
    ({"principal": P_NEW, "coa": USER_TOKEN}, True),  # the principal token, and only it
])
def test_a_user_token_in_a_renewal_is_held_nowhere_and_written_nowhere(carrier, fresh, taken):
    """A renewal has one credential. What a request says under ``coa`` — the shape a hub
    before 1.0.10 sent — never enters the turn's state and never becomes
    ``coa/user-token``."""
    carrier["launchpad_set_principal"](turn_payload())
    sent = renewal(**fresh)
    assert drive(carrier, sent, never()) == [{"launchpad_renewed": taken}]
    assert USER_TOKEN not in json.dumps(sent)
    assert USER_TOKEN not in json.dumps(carrier["_launchpad_principal_state"])
    assert meta(carrier) == {PRINCIPAL_KEY: P_NEW if taken else P_OLD, CALLER_KEY: CALLER}
    assert USER_TOKEN.encode() not in signed(carrier).content


def test_the_policy_session_header_follows_the_renewed_principal_token(carrier):
    """The header is read off the token the turn carries; a renewal by the hub keeps the
    session, and whatever it says is what is sent."""
    carrier["launchpad_set_principal"](turn_payload(coa=False))
    other = synthetic_jwt("hub", alg="ES256", psid="psid-2")
    assert drive(carrier, renewal(principal=other), never()) == [{"launchpad_renewed": True}]
    assert signed(carrier, "hr-database___list").headers[PSID_HEADER] == "psid-2"


def test_the_running_turn_still_ends_and_clears_after_a_renewal(carrier):
    """The turn's end recognises itself by the token it STARTED with."""
    seen: list = []

    def renew_from_another_request() -> list:
        out: list = []
        thread = threading.Thread(target=lambda: out.extend(drive(carrier, renewal(), never())))
        thread.start()
        thread.join(5)
        return out

    async def turn_body():
        seen.append(meta(carrier))
        # the hub's renewal arrives while this turn is running
        assert renew_from_another_request() == [{"launchpad_renewed": True}]
        seen.append(meta(carrier))
        yield "event"

    assert drive(carrier, turn_payload(), turn_body()) == ["event"]
    assert [m[PRINCIPAL_KEY] for m in seen] == [P_OLD, P_NEW]
    assert all(TOKEN_KEY not in m for m in seen)
    # the turn is over: nothing is carried any more, and a late renewal finds no turn
    request = signed(carrier)
    assert b"_meta" not in request.content and PSID_HEADER not in request.headers
    assert drive(carrier, renewal(), never()) == [{"launchpad_renewed": False}]
    assert b"_meta" not in signed(carrier).content


def test_a_turn_that_fails_after_a_renewal_clears_as_well(carrier):
    async def broken():
        assert carrier["launchpad_renew"](renewal()) is True
        yield "event"
        raise RuntimeError("the model call failed")

    with pytest.raises(RuntimeError):
        drive(carrier, turn_payload(), broken())
    assert b"_meta" not in signed(carrier).content


def test_the_next_turn_is_not_cleared_by_the_end_of_the_one_before(carrier):
    """A turn whose token was renewed ends after the next one has started (the hub never
    lets that happen; the carrier does not rely on it)."""
    first = carrier["launchpad_set_principal"](turn_payload())
    assert carrier["launchpad_renew"](renewal()) is True
    second_token = synthetic_jwt("hub", alg="ES256", psid="psid-9")
    carrier["launchpad_set_principal"](turn_payload(turn="turn-2", principal=second_token))
    carrier["launchpad_clear_principal"](first)
    assert meta(carrier)[PRINCIPAL_KEY] == second_token


@pytest.mark.parametrize("state, sent", [
    (turn_payload(), renewal(turn="turn-2")),  # another turn's renewal
    (turn_payload(turn=None), renewal()),  # a turn that was given no id takes none
    (None, renewal()),  # no turn is running
    (turn_payload(principal=None), renewal()),  # no principal token: none is introduced
    (turn_payload(principal=None), renewal(principal=P_NEW)),
    (turn_payload(coa=False), renewal(coa=USER_TOKEN)),  # a user token renews nothing
    (turn_payload(), renewal(coa=USER_TOKEN)),
    (turn_payload(), {"launchpad": {"renew": {"turn": "turn-1"}}}),  # nothing to renew
    (turn_payload(), {"launchpad": {"renew": {"turn": "turn-1", "principal": ""}}}),
    (turn_payload(), {"launchpad": {"renew": {"turn": "turn-1", "principal": 7}}}),
    (turn_payload(), {"launchpad": {"renew": {"principal": P_NEW}}}),  # names no turn
    (turn_payload(), {"launchpad": {"renew": "token"}}),
    (turn_payload(), {"launchpad": {"renew": None}}),
])
def test_a_renewal_that_does_not_fit_the_running_turn_changes_nothing(carrier, state, sent):
    state, sent = copy.deepcopy(state), copy.deepcopy(sent)  # the carrier takes things out
    if state is not None:
        carrier["launchpad_set_principal"](state)
    before = (signed(carrier).content, dict(signed(carrier).headers))
    assert drive(carrier, sent, never()) == [{"launchpad_renewed": False}]
    assert (signed(carrier).content, dict(signed(carrier).headers)) == before
    assert "renew" not in sent["launchpad"]


def test_an_ordinary_turn_is_not_mistaken_for_a_renewal(carrier):
    assert carrier["launchpad_renew"]({"prompt": "hi"}) is None
    assert carrier["launchpad_renew"]({"prompt": "hi", "launchpad": {"bundle": "b:1"}}) is None
    assert carrier["launchpad_renew"]({"prompt": "hi", "launchpad": {"turn": "turn-1"}}) is None
    assert carrier["launchpad_renew"](None) is None


# ─── the plain Strands template ────────────────────────────────────────────────


def test_the_strands_entrypoint_answers_a_renewal_before_it_looks_at_the_prompt(
        tmp_path, monkeypatch):
    """Its entrypoint refuses an empty prompt; a renewal has one and must not be refused."""
    import importlib.util

    from app.templates.strands_agent import render_main_py
    from tests.policy_principal.test_principal_render import GW_SPEC

    target = tmp_path / "renewal_main.py"
    target.write_text(render_main_py(GW_SPEC, principal_carrier=True), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("renewal_main", target)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def invoke(payload: dict) -> list:
        async def run() -> list:
            return [event async for event in module.invoke(payload, None)]

        return asyncio.run(run())

    assert invoke({"prompt": "", "launchpad": {"renew": {
        "turn": "turn-1", "principal": P_NEW}}}) == [{"launchpad_renewed": False}]  # no turn
    module.launchpad_set_principal(turn_payload(coa=False))
    assert invoke({"prompt": "", "launchpad": {"renew": {
        "turn": "turn-1", "principal": P_NEW}}}) == [{"launchpad_renewed": True}]
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode()
    assert json.loads(module.launchpad_principal_body(body))["params"]["_meta"] == {
        PRINCIPAL_KEY: P_NEW}
    # and an empty prompt that is NOT a renewal is still refused
    assert invoke({"prompt": ""})[0]["event"] == "error"


def test_without_the_carrier_the_strands_template_has_no_renewal_code():
    from app.templates.strands_agent import render_main_py
    from tests.policy_principal.test_principal_render import GW_SPEC

    off = render_main_py(GW_SPEC)
    assert "launchpad_renew" not in off and "launchpad-principal-renewal" not in off
    on = render_main_py(GW_SPEC, principal_carrier=True)
    assert on.count("# <launchpad-principal-renewal:v1>") == 1
    assert on.index("launchpad-principal-renewal:v1") < on.index(
        "payload must include a non-empty 'prompt'")
