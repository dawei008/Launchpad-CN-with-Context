"""Binding an account to a sender of a chat channel (`docs/cn/interfaces/channels.md` §3):
its own page, routes and code; the number; one account, one sender; the record."""

from __future__ import annotations

import contextlib
import threading

import pytest

from app.core.config import get_settings
from app.core.db import SessionLocal
from app.models.ledger import ApiCredential, ChannelBinding, ChannelPairing
from app.services import api_access, channels
from tests.api_access.conftest import approve, paired, poll, start
from tests.channels.conftest import (
    ADA,
    APP_ID,
    BOB,
    PAGE,
    S1,
    S2,
    S3,
    SENDER,
    TENANT,
    WS,
    bound,
    channel,
    confirm,
    console,
    credentials,
    events,
    hand_in,
    number,
    open_binding,
    opened,
    rows,
    sender,
    signed_in,
    via,
)
from tests.coa_delegation.conftest import make_agent

# ─── the walk ────────────────────────────────────────────────────────────────────────


def test_the_walk_from_a_message_to_a_credential_of_the_person(browser, provider, admin, bot):
    ada = signed_in(browser, provider, admin)
    ch = channel()
    request = opened(bot, ch)
    # the channel's process is told the binding page (never the program's) and a code of
    # ten letters; the address carries no code
    assert request["page"].endswith(f"{PAGE}?view=bind") and request["sender"] == "…st0001"
    code = request["code"]
    assert len(code) == 11 and code[5] == "-" and code.replace("-", "").isalpha()
    shown = browser.get(f"/api/auth/channel-bindings/{code}")
    assert shown.status_code == 200 and shown.headers["cache-control"] == "no-store"
    page = shown.json()
    # what the page says is what the console knows: the channel, its Agent, its
    # environment, the sender's tail — and nothing for the person to choose
    assert page["channel"] == {"kind": "feishu", "name": "数据助手"}
    assert page["agent"]["id"] == ch["agent"].id and page["workspace"]["id"] == WS
    assert page["sender"] == "…st0001" and page["credential_ttl_seconds"] == 7 * 86400
    assert set(page) == {"code", "channel", "agent", "workspace", "sender", "requested_at",
                         "expires_at", "credential_ttl_seconds"}
    assert credentials() == []
    back = confirm(browser, provider, code)
    # back to the binding page, with its code: the page then asks for the number
    assert back.headers["location"] == f"{PAGE}?view=bind&confirmed=1&code={code}"
    assert credentials() == []                       # confirmed is not handed over
    got = hand_in(bot, ch, request["device_code"], number(browser, code))
    assert got.status_code == 200 and got.headers["cache-control"] == "no-store"
    answer = got.json()
    # the answer says WHOSE credential it is: the channel's process tells the sender
    assert answer["username"] == "ada" and answer["agent_id"] == ch["agent"].id
    assert answer["replaced"] == [] and answer["access_token"].startswith("lpat_")
    (row,) = credentials(ada.id)
    assert row.origin == "channel" and row.workspace_id == WS
    assert answer["access_token"] not in str(vars(row))          # its hash only
    (binding,) = rows(ChannelBinding)
    assert (binding.credential_id, binding.channel_id, binding.subject, binding.user_id) == (
        row.id, ch["id"], S1, ada.id)
    assert events() == [("bound", None, S1, "ada")]
    assert rows(ChannelPairing) == []                 # the number is gone with the request
    # the same device code again finds nothing
    assert hand_in(bot, ch, request["device_code"], "000000").status_code == 404
    listed = browser.get("/api/auth/api-credentials").json()["credentials"]
    assert listed[0]["origin"] == "channel" and listed[0]["channel"] == {
        "kind": "feishu", "name": "数据助手", "agent_id": ch["agent"].id, "sender": "…st0001"}


def test_declining_ends_the_request(browser, provider, admin, bot):
    signed_in(browser, provider, admin)
    ch = channel()
    request = opened(bot, ch)
    assert browser.post(f"/api/auth/channel-bindings/{request['code']}/deny").json() == {
        "denied": True}
    gone = hand_in(bot, ch, request["device_code"], None)
    assert gone.status_code == 410 and gone.json()["code"] == "pairing.denied"
    assert rows(ChannelPairing) == []


def test_a_new_request_of_the_same_sender_replaces_the_one_waiting(browser, provider, admin,
                                                                   bot):
    signed_in(browser, provider, admin)
    ch = channel()
    first, second = opened(bot, ch), opened(bot, ch)
    assert browser.get(f"/api/auth/channel-bindings/{first['code']}").status_code == 404
    assert hand_in(bot, ch, first["device_code"], None).status_code == 404
    assert browser.get(f"/api/auth/channel-bindings/{second['code']}").status_code == 200
    assert len(rows(ChannelPairing)) == 1


# ─── a binding is not a program's pairing ────────────────────────────────────────────


def test_neither_page_finds_the_other_kinds_request(browser, provider, admin, bot, program):
    signed_in(browser, provider, admin)
    ch = channel()
    binding, pairing = opened(bot, ch), start(program, client_name="lpapi 1.0")
    for path in ("", "/approve", "/deny"):
        method = browser.get if path == "" else browser.post
        body = {"json": {"workspace_id": WS}} if path == "/approve" else {}
        # the program's page does not find a binding code …
        refused = method(f"/api/auth/pairings/{binding['code']}{path}", **body)
        assert refused.status_code == 404 and refused.json()["code"] == "pairing.not_found", path
        # … and the binding page does not find a program's user code
        refused = method(f"/api/auth/channel-bindings/{pairing['user_code']}{path}")
        assert refused.status_code == 404, path
        assert refused.json()["code"] == "channel.binding_not_found", path
    assert browser.get(f"/api/auth/channel-bindings/{pairing['user_code']}/number"
                       ).status_code == 404
    # both are still open, untouched
    assert browser.get(f"/api/auth/pairings/{pairing['user_code']}").status_code == 200
    assert browser.get(f"/api/auth/channel-bindings/{binding['code']}").status_code == 200


def test_a_confirmed_binding_is_not_handed_over_by_the_programs_routes(browser, provider,
                                                                       admin, bot, program):
    signed_in(browser, provider, admin)
    ch = channel()
    request = opened(bot, ch)
    confirm(browser, provider, request["code"])
    number(browser, request["code"])
    for client in (program, bot):
        assert poll(client, request["device_code"]).status_code == 404
    # nor by the console page's own collection
    assert browser.post("/api/auth/api-credentials/collect").status_code == 409
    assert credentials() == []
    db = SessionLocal()
    try:   # the service says the same, whoever calls it
        with pytest.raises(api_access.Invalid):
            api_access.collect(db, request["device_code"])
    finally:
        db.close()


@pytest.mark.parametrize("said", [
    {"client_name": "数据助手"},                       # the channel's name
    {"client_name": "数据 助手 (v2)"},                 # … with other spacing and a suffix
    {"client_name": "数据助"},                         # … most of it
    {"client_name": "飞书机器人"}, {"client_name": "Feishu  Bot"}, {"client_name": "ＬＡＲＫ"},
    {"client_name": "my-robot"}, {"client_name": "数据机器人"},
    {"client_name": "lpapi", "client_host": "飞书 …st0001"},   # the machine it reports
])
def test_a_program_may_not_be_called_like_a_channel_or_its_bot(app, bot, program, said):
    channel()
    refused = program.post("/v1/auth/pairings", json=said)
    assert refused.status_code == 422 and refused.json()["code"] == "pairing.name_reserved"
    assert rows(channels.ApiPairing) == []


def test_other_names_pair_as_before(browser, provider, admin, bot, program):
    signed_in(browser, provider, admin)
    channel()
    opened_ = start(program, client_name="lpapi 1.0", client_host="build-box-3")
    back = approve(browser, provider, opened_["user_code"])
    assert back.headers["location"] == f"{PAGE}?view=pair&confirmed=1"
    assert poll(program, opened_["device_code"]).status_code == 200


# ─── the number ──────────────────────────────────────────────────────────────────────


def test_nothing_handed_in_counts_before_a_number_was_shown(browser, provider, admin, bot):
    signed_in(browser, provider, admin)
    ch = channel()
    request = opened(bot, ch)
    waiting = hand_in(bot, ch, request["device_code"], "123456")
    assert waiting.status_code == 202 and waiting.json()["status"] == "pending"
    confirm(browser, provider, request["code"])
    # confirmed, the number not shown yet: no digits can be "the number"
    for digits in ("123456", "000000", "", None):
        waiting = hand_in(bot, ch, request["device_code"], digits)
        assert waiting.status_code == 202, digits
        assert waiting.json()["status"] == "awaiting_number", digits
    assert credentials() == []
    (fact,) = rows(ChannelPairing)
    assert fact.echo is None and fact.echo_misses == 0     # and none of it was a miss
    assert hand_in(bot, ch, request["device_code"],
                   number(browser, request["code"])).status_code == 200


def test_the_number_is_shown_to_the_account_that_confirmed_and_never_cached(app, provider,
                                                                            admin, bot):
    with console(app) as hers, console(app) as his, console(app) as nobody:
        signed_in(hers, provider, admin)
        signed_in(his, provider, admin, BOB)
        ch = channel()
        request = opened(bot, ch)
        path = f"/api/auth/channel-bindings/{request['code']}/number"
        assert hers.get(path).status_code == 404            # before the password
        confirm(hers, provider, request["code"])
        assert his.get(path).status_code == 404             # another account
        assert nobody.get(path).status_code == 401          # no session
        shown = hers.get(path)
        assert shown.status_code == 200
        assert shown.headers["cache-control"] == "no-store"
        assert shown.headers["pragma"] == "no-cache"
        body = shown.json()
        assert len(body["number"]) == 6 and body["number"].isdigit() and body["tries"] == 5
        assert body["channel"]["name"] == "数据助手" and body["sender"] == "…st0001"
        assert hers.get(path).json()["number"] == body["number"]      # made once


def test_two_pages_opened_together_read_one_number(browser, provider, admin, bot):
    ada = signed_in(browser, provider, admin)
    ch = channel()
    request = opened(bot, ch)
    confirm(browser, provider, request["code"])
    seen: list[str] = []

    def read() -> None:
        db = SessionLocal()
        try:
            user = db.get(type(ada), ada.id)
            seen.append(channels.number_for(db, user, request["code"])["number"])
        finally:
            db.close()

    threads = [threading.Thread(target=read) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(seen) == 8 and len(set(seen)) == 1


def test_the_number_counts_only_from_the_sender_the_request_was_opened_for(browser, provider,
                                                                           admin, bot):
    signed_in(browser, provider, admin)
    ch = channel()
    request = opened(bot, ch, S1)
    confirm(browser, provider, request["code"])
    digits = number(browser, request["code"])
    for other in (S2, None, S1 + "x"):
        refused = hand_in(bot, ch, request["device_code"], digits, other)
        assert refused.status_code == 403, other
        assert refused.json()["code"] == "channel.sender_mismatch", other
    assert credentials() == [] and rows(ChannelPairing)[0].echo_misses == 0
    assert hand_in(bot, ch, request["device_code"], digits, S1).status_code == 200


def test_five_wrong_numbers_spend_the_request(browser, provider, admin, bot):
    signed_in(browser, provider, admin)
    ch = channel()
    request = opened(bot, ch)
    confirm(browser, provider, request["code"])
    digits = number(browser, request["code"])
    wrong = f"{(int(digits) + 1) % 1000000:06d}"
    answers = [hand_in(bot, ch, request["device_code"], wrong) for _ in range(5)]
    assert [a.status_code for a in answers] == [403, 403, 403, 403, 410]
    assert [a.json()["detail"]["tries"] for a in answers[:4]] == [4, 3, 2, 1]
    assert answers[0].json()["code"] == "channel.number_wrong"
    # spent: the right number afterwards finds nothing
    assert hand_in(bot, ch, request["device_code"], digits).status_code == 404
    assert credentials() == [] and rows(ChannelPairing) == [] and events() == []


def test_wrong_numbers_handed_in_together_are_counted_one_after_another(browser, provider,
                                                                        admin, bot):
    """Twenty-four wrong numbers at once, each on its own connection to the real SQLite
    ledger: exactly four are told to try again, the request is spent, nothing fails."""
    signed_in(browser, provider, admin)
    ch = channel()
    request = opened(bot, ch)
    confirm(browser, provider, request["code"])
    digits = number(browser, request["code"])
    wrong = f"{(int(digits) + 1) % 1000000:06d}"
    outcomes: list[str] = []
    gate = threading.Barrier(24)

    def hand() -> None:
        db = SessionLocal()
        try:
            gate.wait()
            channels.collect(db, db.get(channels.Channel, ch["id"]), request["device_code"],
                             wrong, S1)
            outcomes.append("handed over")
        except channels.AppError as error:
            outcomes.append(error.code)
        except api_access.Invalid:
            outcomes.append("gone")
        except Exception as error:  # noqa: BLE001 — the point of the test
            outcomes.append(f"failed: {type(error).__name__}")
        finally:
            db.close()

    threads = [threading.Thread(target=hand) for _ in range(24)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(outcomes) == 24
    assert outcomes.count("channel.number_wrong") == 4, outcomes
    assert outcomes.count("pairing.denied") == 1, outcomes
    assert outcomes.count("gone") == 19, outcomes
    assert hand_in(bot, ch, request["device_code"], digits).status_code == 404
    assert credentials() == []


def test_the_ledger_counts_wrong_numbers_one_after_another_without_the_lock(
        browser, provider, admin, bot, monkeypatch):
    """The same without the lock every account change takes — as two back-end processes
    on one ledger would be: the count is the ledger's own conditional write, so exactly
    four are told to try again, nothing fails, and the right number afterwards is too
    late. Three requests in a row, each with its own confirmation."""
    signed_in(browser, provider, admin)
    ch = channel()
    monkeypatch.setattr(channels.users_service, "account_mutation_lock", contextlib.nullcontext)
    for _round in range(3):
        request = opened(bot, ch)
        confirm(browser, provider, request["code"])
        digits = number(browser, request["code"])
        wrong = f"{(int(digits) + 1) % 1000000:06d}"
        outcomes: list[str] = []
        gate = threading.Barrier(24)

        def hand(request=request, wrong=wrong, gate=gate, outcomes=outcomes) -> None:
            db = SessionLocal()
            try:
                gate.wait()
                channels.collect(db, db.get(channels.Channel, ch["id"]),
                                 request["device_code"], wrong, S1)
                outcomes.append("handed over")
            except channels.AppError as error:
                outcomes.append(error.code)
            except api_access.Invalid:
                outcomes.append("gone")
            except Exception as error:  # noqa: BLE001 — the point of the test
                outcomes.append(f"failed: {type(error).__name__}: {error}")
            finally:
                db.close()

        threads = [threading.Thread(target=hand) for _ in range(24)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert len(outcomes) == 24
        assert outcomes.count("channel.number_wrong") == 4, outcomes
        assert set(outcomes) <= {"channel.number_wrong", "pairing.denied", "gone"}, outcomes
        assert hand_in(bot, ch, request["device_code"], digits).status_code == 404
        assert credentials() == [] and rows(ChannelPairing) == []


def test_a_try_is_taken_before_the_number_is_compared(browser, provider, admin, bot,
                                                      monkeypatch):
    """One of the five tries is taken, by the conditional write, BEFORE the number handed
    in is looked at: however many are handed in together, five are compared."""
    signed_in(browser, provider, admin)
    ch = channel()
    request = opened(bot, ch)
    confirm(browser, provider, request["code"])
    digits = number(browser, request["code"])
    order: list[str] = []
    take, compare = channels._take_try, channels.hmac.compare_digest

    def taking(*args, **kwargs):
        order.append("try")
        return take(*args, **kwargs)

    def comparing(a, b):
        order.append("number" if b == digits.encode() else "other")
        return compare(a, b)

    monkeypatch.setattr(channels, "_take_try", taking)
    monkeypatch.setattr(channels.hmac, "compare_digest", comparing)
    wrong = f"{(int(digits) + 1) % 1000000:06d}"
    assert hand_in(bot, ch, request["device_code"], wrong).status_code == 403
    assert order[-2:] == ["try", "number"] and order.count("number") == 1, order
    del order[:]
    assert hand_in(bot, ch, request["device_code"], digits).status_code == 200
    assert order[-2:] == ["try", "number"], order


NOT_A_NUMBER = ["４８２９１３", "٤٨٢٩١٣", "১২৩৪৫৬", "数字数字数字", "12345", "1234567", " 123456",
                "12345a", "12 345", "+12345", "1e5000"]


@pytest.mark.parametrize("handed", NOT_A_NUMBER)
def test_what_is_not_six_ascii_digits_is_refused_and_spends_no_try(browser, provider, admin,
                                                                   bot, handed):
    """Full-width digits, another script's digits, anything else: it cannot be the number,
    so it is the channel process's mistake (422) and none of the person's five tries."""
    signed_in(browser, provider, admin)
    ch = channel()
    request = opened(bot, ch)
    # at every state of the request the answer is the same and says nothing about it
    before = hand_in(bot, ch, request["device_code"], handed)
    confirm(browser, provider, request["code"])
    digits = number(browser, request["code"])
    for answer in (before, *(hand_in(bot, ch, request["device_code"], handed)
                             for _ in range(6))):
        assert answer.status_code == 422, answer.text
        assert answer.json()["code"] == "channel.number_malformed"
    shown = browser.get(f"/api/auth/channel-bindings/{request['code']}/number").json()
    assert shown["tries"] == 5 and shown["number"] == digits
    assert hand_in(bot, ch, request["device_code"], digits).status_code == 200


@pytest.mark.parametrize("subject", [S1 + "é", sender("ou_ｆｉｒｓｔ"), "发送人"])
def test_a_sender_that_is_not_ascii_is_another_sender(browser, provider, admin, bot, subject):
    signed_in(browser, provider, admin)
    ch = channel()
    request = opened(bot, ch)
    confirm(browser, provider, request["code"])
    digits = number(browser, request["code"])
    refused = bot.post("/v1/channel/bindings/token",
                       json={"device_code": request["device_code"], "number": digits},
                       headers={**ch["headers"], SENDER: subject.encode("utf-8")})
    assert refused.status_code == 403 and refused.json()["code"] == "channel.sender_mismatch"
    db = SessionLocal()
    try:   # the service says the same of a string no header could carry
        with pytest.raises(channels.AppError) as error:
            channels.collect(db, db.get(channels.Channel, ch["id"]), request["device_code"],
                             digits, subject)
        assert error.value.code == "channel.sender_mismatch"
    finally:
        db.close()
    # not a try, and no request is opened for one either
    assert open_binding(bot, ch, subject).status_code == 422
    assert hand_in(bot, ch, request["device_code"], digits).status_code == 200


def test_a_request_is_gone_after_its_ten_minutes_number_and_all(browser, provider, admin, bot,
                                                                clock):
    signed_in(browser, provider, admin)
    ch = channel()
    request = opened(bot, ch)
    confirm(browser, provider, request["code"])
    digits = number(browser, request["code"])
    clock.forward(minutes=11)
    late = hand_in(bot, ch, request["device_code"], digits)
    assert late.status_code == 410 and late.json()["code"] == "pairing.expired"
    assert rows(ChannelPairing) == [] and credentials() == []
    # a request nobody polls again is swept with the next one opened
    stale = opened(bot, ch, S2)
    clock.forward(minutes=11)
    opened(bot, ch, S3)
    assert [fact.subject for fact in rows(ChannelPairing)] == [S3]
    assert browser.get(f"/api/auth/channel-bindings/{stale['code']}").status_code == 404


# ─── whose environment, whose sender ─────────────────────────────────────────────────


def test_the_environment_is_the_channels_and_nothing_the_person_chooses(browser, provider,
                                                                        admin, bot):
    ada = signed_in(browser, provider, admin)
    ch = channel()
    request = opened(bot, ch)
    # a body naming an environment changes nothing: the route reads none
    asked = browser.post(f"/api/auth/channel-bindings/{request['code']}/approve",
                         json={"workspace_id": "elsewhere"})
    assert asked.status_code == 200
    # without a grant to the channel's environment the account cannot bind
    assert admin.patch(f"/api/users/{ada.id}", json={"workspace_ids": []}).status_code == 200
    refused = browser.post(f"/api/auth/channel-bindings/{request['code']}/approve")
    assert refused.status_code == 403
    assert refused.json()["code"] == "channel.no_environment_grant"


def test_a_request_is_opened_only_for_a_sender_of_the_channels_app_and_organization(app, bot):
    ch = channel()
    for subject in (sender("ou_x", app_id="cli_other"), sender("ou_x", tenant="another"),
                    "ou_x", f"{APP_ID}:{TENANT}:", f"{APP_ID}:{TENANT}:ou x",
                    f"{APP_ID}:{TENANT}:ou_x:more"):
        refused = open_binding(bot, ch, subject)
        assert refused.status_code == 422, subject
        assert refused.json()["code"] == "channel.invalid_sender", subject
    assert rows(ChannelPairing) == []


def test_a_channel_without_an_organization_binds_nobody(app, bot):
    ch = channel(tenant=None)
    assert open_binding(bot, ch, S1).status_code == 422
    db = SessionLocal()
    try:
        channels.set_tenant(db, ch["id"], TENANT)
        with pytest.raises(channels.AppError) as refused:   # another one is another channel
            channels.set_tenant(db, ch["id"], "another")
        assert refused.value.code == "channel.tenant_set"
    finally:
        db.close()
    assert open_binding(bot, ch, S1).status_code == 200


def test_one_chat_application_has_one_active_channel(app):
    channel()
    db = SessionLocal()
    try:
        with pytest.raises(channels.AppError) as refused:
            channels.register(db, kind="feishu", workspace_id=WS, agent_id=make_agent(
                name="second").id, name="另一个", app_id=APP_ID, tenant_key=TENANT)
        assert refused.value.code == "channel.app_in_use"
    finally:
        db.close()


# ─── one account, one sender ─────────────────────────────────────────────────────────


def test_binding_the_account_to_another_sender_ends_the_first_and_names_it(browser, provider,
                                                                           admin, bot):
    ada = signed_in(browser, provider, admin)
    ch = channel()
    first = bound(bot, browser, provider, ch, S1)
    second = bound(bot, browser, provider, ch, S2)
    # the answer names the sender that lost the binding: the channel's process tells them
    assert second["replaced"] == [S1]
    (row,) = credentials(ada.id)
    assert row.id == second["credential_id"]
    assert [(b.subject, b.credential_id) for b in rows(ChannelBinding)] == [(S2, row.id)]
    assert bot.get("/v1/me", headers=via(ch, first["access_token"], S1)).status_code == 401
    assert bot.get("/v1/me", headers=via(ch, second["access_token"], S2)).status_code == 200
    assert events() == [("bound", None, S1, "ada"),
                        ("ended", "account_bound_elsewhere", S1, "ada"),
                        ("bound", None, S2, "ada")]


def test_the_same_sender_binding_again_replaces_its_own_and_tells_nobody(browser, provider,
                                                                         admin, bot):
    signed_in(browser, provider, admin)
    ch = channel()
    first = bound(bot, browser, provider, ch, S1)
    second = bound(bot, browser, provider, ch, S1)
    assert second["replaced"] == [] and len(credentials()) == 1
    assert bot.get("/v1/me", headers=via(ch, first["access_token"], S1)).status_code == 401
    assert [e[:2] for e in events()] == [("bound", None), ("ended", "rebound_by_sender"),
                                         ("bound", None)]


def test_a_sender_bound_to_another_account_is_that_accounts_from_then_on(app, provider, admin,
                                                                         bot):
    with console(app) as hers, console(app) as his:
        signed_in(hers, provider, admin)
        signed_in(his, provider, admin, BOB)
        ch = channel()
        hers_ = bound(bot, hers, provider, ch, S1)
        his_ = bound(bot, his, provider, ch, S1, BOB)
        # Bob confirmed the request Ada's sender opened: the answer says so, and Ada's
        # binding of that sender is over. Nobody else lost a sender.
        assert his_["username"] == "bob" and his_["replaced"] == []
        assert bot.get("/v1/me", headers=via(ch, hers_["access_token"], S1)).status_code == 401
        assert bot.get("/v1/me", headers=via(ch, his_["access_token"], S1)).json()[
            "username"] == "bob"


def test_two_accounts_and_two_senders_do_not_touch_each_other(app, provider, admin, bot):
    with console(app) as hers, console(app) as his:
        signed_in(hers, provider, admin)
        signed_in(his, provider, admin, BOB)
        ch = channel()
        hers_ = bound(bot, hers, provider, ch, S1)
        his_ = bound(bot, his, provider, ch, S2, BOB)
        assert his_["replaced"] == []
        assert bot.get("/v1/me", headers=via(ch, hers_["access_token"], S1)).json()[
            "username"] == "ada"
        assert bot.get("/v1/me", headers=via(ch, his_["access_token"], S2)).json()[
            "username"] == "bob"
        assert len(rows(ApiCredential)) == 2


def test_the_ledger_itself_refuses_a_second_binding_of_a_sender_or_an_account(browser, provider,
                                                                              admin, bot):
    from sqlalchemy.exc import IntegrityError

    ada = signed_in(browser, provider, admin)
    ch = channel()
    bound(bot, browser, provider, ch, S1)
    for subject, user_id in ((S1, "somebody-else"), (S2, ada.id)):
        db = SessionLocal()
        try:
            db.add(ChannelBinding(credential_id="made-up", channel_id=ch["id"],
                                  subject=subject, user_id=user_id))
            with pytest.raises(IntegrityError):
                db.commit()
        finally:
            db.close()


def test_the_confirmation_of_a_channel_that_was_ended_meanwhile_confirms_nothing(
        browser, provider, admin, bot):
    from tests.api_access.conftest import reauth

    signed_in(browser, provider, admin)
    ch = channel()
    request = opened(bot, ch)
    asked = browser.post(f"/api/auth/channel-bindings/{request['code']}/approve")
    db = SessionLocal()
    try:
        channels.end(db, ch["id"])
    finally:
        db.close()
    back = reauth(browser, provider, asked.json()["redirect"], ADA)
    assert "confirmed" not in back.headers["location"] and "error=" in back.headers["location"]
    assert credentials() == []


def test_a_binding_whose_credential_is_already_gone_still_leaves_its_ending(browser, provider,
                                                                            admin, bot):
    """Credential and binding go together everywhere; a binding found WITHOUT its
    credential means something went wrong elsewhere — the more reason to record its end."""
    ada = signed_in(browser, provider, admin)
    ch = channel()
    first = bound(bot, browser, provider, ch, S1)
    db = SessionLocal()
    try:
        db.delete(db.get(ApiCredential, first["credential_id"]))
        db.commit()
    finally:
        db.close()
    assert [b.credential_id for b in rows(ChannelBinding)] == [first["credential_id"]]
    second = bound(bot, browser, provider, ch, S2)
    assert second["replaced"] == [S1]
    assert [b.subject for b in rows(ChannelBinding)] == [S2]
    assert events() == [("bound", None, S1, "ada"),
                        ("ended", "account_bound_elsewhere", S1, "ada"),
                        ("bound", None, S2, "ada")]
    assert len(credentials(ada.id)) == 1


def test_the_binding_page_names_nothing_to_an_account_without_the_environment(
        app, provider, admin, bot):
    """A binding code that reached somebody without a grant to the channel's environment
    tells them neither the Agent nor the environment — only that they cannot bind."""
    agent = make_agent(name="quarterly-figures")
    ch = channel(agent)
    with console(app) as hers:
        ada = signed_in(hers, provider, admin)
        assert admin.patch(f"/api/users/{ada.id}", json={"workspace_ids": []}).status_code == 200
        request = opened(bot, ch)
        shown = hers.get(f"/api/auth/channel-bindings/{request['code']}")
        assert shown.status_code == 403
        assert shown.json()["code"] == "channel.no_environment_grant"
        for told in ("quarterly-figures", agent.id, WS, "数据助手"):
            assert told not in shown.text
        assert admin.patch(f"/api/users/{ada.id}",
                           json={"workspace_ids": [WS]}).status_code == 200
        assert hers.get(f"/api/auth/channel-bindings/{request['code']}").status_code == 200


# ─── the account's limit of credentials ──────────────────────────────────────────────


def test_binding_again_at_the_credential_limit_replaces_and_does_not_add(
        browser, provider, admin, bot, program, monkeypatch):
    """An account that holds as many credentials as it may, one of them this channel's
    binding: binding again ends that one in the same commit, so the limit is not in the
    way — for the same sender and for another sender of the same account."""
    monkeypatch.setattr(get_settings(), "api_access_max_per_user", 2)
    ada = signed_in(browser, provider, admin)
    ch = channel()
    paired(program, browser, provider, client_name="lpapi 1.0")
    first = bound(bot, browser, provider, ch, S1)
    assert len(credentials(ada.id)) == 2                       # at the limit
    again = bound(bot, browser, provider, ch, S1)              # the same sender
    assert again["credential_id"] != first["credential_id"]
    moved = bound(bot, browser, provider, ch, S2)              # another sender, same account
    assert moved["replaced"] == [S1]
    held = credentials(ada.id)
    assert len(held) == 2 and [b.subject for b in rows(ChannelBinding)] == [S2]
    assert sorted(c.origin for c in held) == ["channel", "pairing"]


def test_a_binding_that_replaces_nothing_of_the_account_is_held_to_the_limit(
        app, provider, admin, bot, program, monkeypatch):
    """What is not counted is what the binding ends OF THE SAME ACCOUNT. A sender bound to
    somebody else frees nothing of mine, and neither does my binding on another channel."""
    monkeypatch.setattr(get_settings(), "api_access_max_per_user", 2)
    with console(app) as hers, console(app) as his:
        ada = signed_in(hers, provider, admin)
        bob = signed_in(his, provider, admin, BOB)
        ch = channel()
        other = channel(make_agent(name="other"), name="排班助手", app_id="cli_zzzzzzzzzzzz")
        adas = bound(bot, hers, provider, ch, S1)
        paired(program, his, provider, BOB, client_name="lpapi 1.0")
        bound(bot, his, provider, other, sender("ou_bob", app_id="cli_zzzzzzzzzzzz"), BOB)
        assert len(credentials(bob.id)) == 2                   # Bob is at his limit
        # Bob confirms a request of Ada's sender on the first channel: it would end ADA's
        # binding, not one of his
        request = opened(bot, ch, S1)
        back = confirm(his, provider, request["code"], BOB)
        assert back.status_code == 302 and "error=api_access.too_many" in back.headers["location"]
        assert hand_in(bot, ch, request["device_code"], "123456").status_code == 202
        assert len(credentials(bob.id)) == 2
        # Ada's binding is untouched
        assert bot.get("/v1/me", headers=via(ch, adas["access_token"])).status_code == 200
        assert [c.id for c in credentials(ada.id)] == [adas["credential_id"]]

