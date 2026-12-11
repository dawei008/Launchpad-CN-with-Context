"""A turn through a chat channel (`docs/cn/interfaces/channels.md` §4): the person's own,
through the interceptor like any `/v1` turn — and what a channel credential, a channel key
and each of them alone are good for."""

from __future__ import annotations

import pytest

from app.core.db import SessionLocal
from app.models.ledger import ChannelBinding, ChatSession
from app.policy.contracts import codec
from tests.api_access.conftest import paired
from tests.api_access.test_v1 import bootstrapped  # noqa: F401 — fixture
from tests.channels.conftest import (
    ADA,
    BOB,
    KEY,
    S1,
    S2,
    SENDER,
    bearer,
    bound,
    channel,
    confirm,
    console,
    credentials,
    hand_in,
    number,
    open_binding,
    opened,
    sender,
    signed_in,
    via,
)
from tests.coa_delegation.conftest import SESSION, at_gateway, make_agent
from tests.coa_delegation.test_turn import claims_of

OTHER_APP = "cli_ffffffffffff"


def invoke(client, headers, agent, **body):
    return client.post(f"/v1/agents/{agent.id}/invoke", headers=headers,
                       json={"prompt": "hi", "session_id": SESSION, **body})


def two_channels():
    """Two channels of one environment: two bots, two Agents."""
    first = channel(make_agent(name="analyst"))
    second = channel(make_agent(name="planner"), name="排班助手", app_id=OTHER_APP)
    return first, second


# ─── the turn is the person's ────────────────────────────────────────────────────────


def test_a_turn_through_the_channel_is_the_persons_own(browser, provider, admin, bot, data,
                                                       carrier_on, bootstrapped):  # noqa: F811
    ada = signed_in(browser, provider, admin)
    ch = channel()
    got = bound(bot, browser, provider, ch)
    answer = invoke(bot, via(ch, got["access_token"]), ch["agent"])
    assert answer.status_code == 200, answer.text
    # the same path as any /v1 turn: Ada's own token sealed for the gateway, opened by the
    # interceptor, never in the Runtime request; the entrance says which channel kind
    assert data.coa() is None
    meta = at_gateway(data, ch["agent"], bootstrapped, carrier_on)
    assert claims_of(provider, meta["coa/user-token"])["sub"] == ADA["sub"]
    caller = meta["coa/caller-ref"]
    assert caller["userSub"] == ADA["sub"] and caller["entry"] == "feishu"
    assert "noUserReason" not in caller
    _header, claims = codec.decode_unverified(data.payloads()[-1]["launchpad"]["principal"])
    assert claims["ch"] == "v1" and claims["p"]["kind"] == "user" and claims["p"]["id"] == "ada"
    db = SessionLocal()
    try:
        session = db.query(ChatSession).one()
        assert session.created_by == ada.id and session.source == "feishu"
        assert session.agent_id == ch["agent"].id
    finally:
        db.close()


def test_the_source_is_what_the_credential_was_confirmed_for_not_what_a_request_says(
        browser, provider, admin, bot, program, data, carrier_on, bootstrapped):  # noqa: F811
    signed_in(browser, provider, admin)
    ch = channel()
    script = paired(program, browser, provider, client_name="lpapi 1.0")
    # a program's credential stays a program's whatever headers it adds
    answer = invoke(program, {**bearer(script["access_token"]), SENDER: S1}, ch["agent"])
    assert answer.status_code == 200
    assert at_gateway(data, ch["agent"], bootstrapped, carrier_on)["coa/caller-ref"][
        "entry"] == "api"


# ─── the three limits of a channel credential ────────────────────────────────────────


def test_a_channel_credential_needs_ITS_channels_key(browser, provider, admin, bot, program):
    signed_in(browser, provider, admin)
    first, second = two_channels()
    token = bound(bot, browser, provider, first)["access_token"]
    for path in ("/v1/me", "/v1/agents"):
        assert bot.get(path, headers=via(first, token)).status_code == 200, path
        # without the key; with the OTHER channel's key; with a made-up one
        for headers in ({**bearer(token), SENDER: S1}, via(second, token),
                        {**bearer(token), SENDER: S1, KEY: "lpch_" + "x" * 43}):
            refused = bot.get(path, headers=headers)
            assert refused.status_code == 401, (path, headers.get(KEY, "")[:8])
            assert refused.json()["code"] == "auth.invalid_token"
    for agent in (first["agent"], second["agent"]):
        assert invoke(bot, {**bearer(token), SENDER: S1}, agent).status_code == 401
        assert invoke(bot, via(second, token), agent).status_code == 401
    assert bot.post("/v1/auth/logout", headers=bearer(token)).status_code == 401
    assert len(credentials()) == 1                    # and none of that ended it


def test_a_channel_credential_is_for_the_sender_it_was_confirmed_for(browser, provider, admin,
                                                                     bot):
    signed_in(browser, provider, admin)
    ch = channel()
    token = bound(bot, browser, provider, ch, S1)["access_token"]
    for subject in (S2, S1 + "x", sender("ou_first0001", tenant="another")):
        refused = bot.get("/v1/me", headers=via(ch, token, subject))
        assert refused.status_code == 403, subject
        assert refused.json()["code"] == "channel.sender_mismatch", subject
    no_sender = bot.get("/v1/me", headers={**bearer(token), **ch["headers"]})
    assert no_sender.status_code == 403
    # a sender that is not ASCII is another sender, not a failure
    odd = bot.get("/v1/me", headers={**bearer(token), **ch["headers"],
                                     SENDER: (S1 + "é").encode("utf-8")})
    assert odd.status_code == 403 and odd.json()["code"] == "channel.sender_mismatch"
    assert invoke(bot, via(ch, token, S2), ch["agent"]).status_code == 403


def test_a_channel_credential_reaches_the_channels_agent_and_no_other(browser, provider, admin,
                                                                      bot, data, carrier_on,
                                                                      bootstrapped):  # noqa: F811
    signed_in(browser, provider, admin)
    first, second = two_channels()
    token = bound(bot, browser, provider, first)["access_token"]
    listed = bot.get("/v1/agents", headers=via(first, token)).json()["agents"]
    assert [a["id"] for a in listed] == [first["agent"].id]
    other = invoke(bot, via(first, token), second["agent"])
    assert other.status_code == 404 and other.json()["code"] == "agent.not_found"
    stream = bot.post(f"/v1/agents/{second['agent'].id}/invoke-stream",
                      headers=via(first, token), json={"prompt": "hi"})
    assert stream.status_code == 404
    assert data.payloads() == []                      # nothing was sent anywhere
    assert invoke(bot, via(first, token), first["agent"]).status_code == 200


def test_the_two_channels_bindings_do_not_work_for_each_other(app, provider, admin, bot):
    with console(app) as hers, console(app) as his:
        signed_in(hers, provider, admin)
        signed_in(his, provider, admin, BOB)
        first, second = two_channels()
        s_other = sender("ou_first0001", app_id=OTHER_APP)
        mine = bound(bot, hers, provider, first, S1)["access_token"]
        theirs = bound(bot, his, provider, second, s_other, BOB)["access_token"]
        assert bot.get("/v1/me", headers=via(second, mine, S1)).status_code == 401
        assert bot.get("/v1/me", headers=via(first, theirs, s_other)).status_code == 401
        assert bot.get("/v1/me", headers=via(second, theirs, s_other)).json()[
            "username"] == "bob"


def test_a_channel_credential_whose_binding_row_is_gone_is_nothing(browser, provider, admin,
                                                                   bot, program):
    signed_in(browser, provider, admin)
    ch = channel()
    token = bound(bot, browser, provider, ch)["access_token"]
    db = SessionLocal()
    try:
        db.query(ChannelBinding).delete()
        db.commit()
    finally:
        db.close()
    # not a program's credential either: with the key, without it, from anywhere
    for client, headers in ((bot, via(ch, token)), (bot, bearer(token)),
                            (program, bearer(token))):
        assert client.get("/v1/me", headers=headers).status_code == 401
        assert client.get("/v1/agents", headers=headers).status_code == 401
    assert invoke(program, bearer(token), ch["agent"]).status_code == 401


def test_a_channel_credential_is_no_console_session(browser, provider, admin, bot, app):
    signed_in(browser, provider, admin)
    ch = channel()
    token = bound(bot, browser, provider, ch)["access_token"]
    with console(app) as nobody:
        for headers in (bearer(token), via(ch, token)):
            assert nobody.get("/api/auth/api-credentials", headers=headers).status_code == 401
            assert nobody.get("/api/agents", headers=headers).status_code == 401


# ─── the channel key ─────────────────────────────────────────────────────────────────


def test_the_channel_key_alone_invokes_nothing_and_names_nobody(app, bot, data):
    ch = channel()
    key = ch["key"]
    attempts = [
        ch["headers"], {**ch["headers"], SENDER: S1},        # with or without a sender
        bearer(key), {**bearer(key), SENDER: S1},              # sent as a credential
        {**bearer(key), **ch["headers"], SENDER: S1},
    ]
    for headers in attempts:
        assert bot.get("/v1/me", headers=headers).status_code == 401
        assert bot.get("/v1/agents", headers=headers).status_code == 401
        assert invoke(bot, headers, ch["agent"]).status_code == 401
        assert bot.post("/v1/auth/logout", headers=headers).status_code == 401
    assert data.payloads() == []


def test_a_programs_credential_and_a_channel_key_do_not_mix(browser, provider, admin, bot,
                                                            program):
    signed_in(browser, provider, admin)
    ch = channel()
    script = paired(program, browser, provider, client_name="lpapi 1.0")["access_token"]
    assert program.get("/v1/me", headers=bearer(script)).status_code == 200
    for client in (bot, program):
        refused = client.get("/v1/me", headers=via(ch, script))
        assert refused.status_code == 401
    assert program.get("/v1/me", headers=bearer(script)).status_code == 200   # still its own


def test_the_channel_key_counts_only_from_the_host_itself(browser, provider, admin, bot,
                                                          program):
    signed_in(browser, provider, admin)
    ch = channel()
    token = bound(bot, browser, provider, ch)["access_token"]
    # from another address: nothing of the channel is open
    assert open_binding(program, ch, S2).status_code == 401
    assert hand_in(program, ch, "lpdc_" + "x" * 43, "000000").status_code == 401
    assert program.get("/v1/me", headers=via(ch, token)).status_code == 401
    # through the entrance: the entrance always says whom it forwards for
    for forwarded in ({"X-Forwarded-For": "127.0.0.1"}, {"X-Real-IP": "127.0.0.1"},
                      {"Forwarded": "for=127.0.0.1"}):
        assert open_binding(bot, {"headers": {**ch["headers"], **forwarded}}, S2
                            ).status_code == 401, forwarded
        assert bot.get("/v1/me", headers={**via(ch, token), **forwarded}
                       ).status_code == 401, forwarded
    assert bot.get("/v1/me", headers=via(ch, token)).status_code == 200


def test_a_binding_is_collected_with_its_own_channels_key_only(browser, provider, admin, bot):
    signed_in(browser, provider, admin)
    first, second = two_channels()
    request = opened(bot, first)
    confirm(browser, provider, request["code"])
    digits = number(browser, request["code"])
    # the other channel's key, a made-up key, no key
    assert hand_in(bot, second, request["device_code"], digits).status_code == 404
    assert hand_in(bot, {"headers": {KEY: "lpch_" + "y" * 43}}, request["device_code"],
                   digits).status_code == 401
    assert hand_in(bot, {"headers": {}}, request["device_code"], digits).status_code == 401
    assert credentials() == []
    assert hand_in(bot, first, request["device_code"], digits).status_code == 200


@pytest.mark.parametrize("path", ["/v1/channel/bindings", "/v1/channel/bindings/token"])
def test_the_channels_routes_answer_nobody_without_a_key(app, bot, program, path):
    channel()
    body = {"sender": S1} if path.endswith("bindings") else {"device_code": "lpdc_x"}
    for client in (bot, program):
        refused = client.post(path, json=body)
        assert refused.status_code == 401 and refused.json()["code"] == "channel.invalid_key"
