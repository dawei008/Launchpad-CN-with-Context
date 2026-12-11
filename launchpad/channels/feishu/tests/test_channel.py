"""What the bot does with a message (`feishu_channel/channel.py`): which events count, what
an unbound sender gets, the binding, the turn as that person, and the answer that is not
sent when the binding ended meanwhile."""

from __future__ import annotations

import logging
import threading
import time

import pytest

from feishu_channel import texts
from feishu_channel.channel import _uuid

from .conftest import AGENT, APP, HANDED, REQUEST, TENANT, bind, message, subject

# ─── which events count ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("over", [
    {"app_id": "cli_another"},                      # another application's event
    {"sender_tenant": "another", "header_tenant": "another"},   # another organization
    {"sender_tenant": "another"},                   # a guest: the sender's own organization
    {"header_tenant": "another"},                   # the two keys of the event disagree
    {"sender_type": "bot"},                         # another bot
    {"open_id": ""},
])
def test_an_event_that_is_not_a_person_of_this_organization_writing_to_this_bot_is_dropped(
        world, over, caplog):
    channel, launchpad, messenger, _store = world
    with caplog.at_level(logging.WARNING, logger="feishu-channel"):
        assert channel.on_event(message(**over)) is False
        assert channel.on_event(message(**over)) is False
    assert launchpad.calls == [] and messenger.replies == [] and messenger.notices == []
    named = [r.getMessage() for r in caplog.records if "was ignored" in r.getMessage()]
    assert len(named) <= 1                          # an organization is named once
    assert "revenue" not in " ".join(named)         # and never with what was written


def test_a_channel_without_an_organization_answers_nobody_and_says_which_one_wrote(
        world, caplog):
    channel, launchpad, messenger, _store = world
    channel.tenant_key = None
    with caplog.at_level(logging.WARNING, logger="feishu-channel"):
        assert channel.on_event(message()) is False
    assert launchpad.calls == [] and messenger.replies == []
    # what an operator needs to register the organization
    assert TENANT in caplog.text


def test_a_group_gets_one_fixed_sentence_and_no_data_even_for_a_bound_sender(world):
    channel, launchpad, messenger, _store = world
    bind(world)
    before = len(launchpad.calls)
    channel.on_event(message(chat_type="group"))
    assert messenger.said()[-1] == texts.GROUP and len(launchpad.calls) == before


def test_anything_but_text_gets_one_fixed_sentence(world):
    channel, launchpad, messenger, _store = world
    channel.on_event(message("", message_type="image"))
    assert messenger.said() == [texts.TEXT_ONLY] and launchpad.calls == []


def test_a_message_that_arrives_ten_minutes_old_is_not_answered_with_data(world):
    channel, launchpad, messenger, _store = world
    bind(world)
    before = len(launchpad.calls)
    channel.on_event(message(created_ms=int((time.time() - 900) * 1000)))
    assert messenger.said()[-1] == texts.LATE and len(launchpad.calls) == before


def test_a_message_delivered_again_is_taken_once_and_recorded_before_it_is_handled(world):
    channel, launchpad, messenger, store = world
    event = message()
    seen_when_called: list[bool] = []
    launchpad.answers[("POST", "/v1/channel/bindings")] = lambda *_: (
        seen_when_called.append(not store.first_time(event.message_id)) or (200, REQUEST))
    assert channel.on_event(event) is True
    assert channel.on_event(event) is False and channel.on_event(event) is False
    assert len(messenger.replies) == 1 and launchpad.paths() == ["/v1/channel/bindings"]
    assert seen_when_called == [True]               # the id was on record before the call


# ─── nobody bound ────────────────────────────────────────────────────────────────────


def test_an_unbound_senders_question_opens_a_binding_request_and_goes_nowhere(world, tmp_path):
    channel, launchpad, messenger, _store = world
    launchpad.answers[("POST", "/v1/channel/bindings")] = (200, REQUEST)
    channel.on_event(message("what was revenue in March"))
    (call,) = launchpad.calls
    # one call, for THIS sender, with the channel's part only: no credential, no question
    assert call == {"method": "POST", "path": "/v1/channel/bindings",
                    "body": {"sender": subject()}, "credential": None, "subject": None}
    (said,) = messenger.said()
    # the binding page, the code, and the end of the sender's id to compare on that page
    assert REQUEST["page"] in said and "BCDFG-HJKLM" in said and "…st0001" in said
    assert "不要发给任何人" in said and "revenue" not in said
    assert b"revenue" not in (tmp_path / "store.db").read_bytes()
    assert REQUEST["device_code"].encode() not in (tmp_path / "store.db").read_bytes()


def test_a_question_while_a_request_waits_repeats_the_code_and_asks_for_no_new_one(world):
    channel, launchpad, messenger, _store = world
    launchpad.answers[("POST", "/v1/channel/bindings")] = (200, REQUEST)
    channel.on_event(message())
    channel.on_event(message("and by quarter"))
    assert len(launchpad.calls) == 1 and messenger.said()[0] == messenger.said()[1]
    channel.on_event(message("绑定"))                 # asked for: a new request
    assert len(launchpad.calls) == 2


def test_the_number_is_handed_in_for_the_sender_who_typed_it(world):
    channel, launchpad, messenger, store = world
    bind(world)
    collect = launchpad.calls[-1]
    assert collect["path"] == "/v1/channel/bindings/token"
    assert collect["body"] == {"device_code": REQUEST["device_code"], "number": "482913"}
    assert collect["subject"] == subject() and collect["credential"] is None
    # whose account: the one sign that somebody else confirmed this sender's request
    assert "绑定完成：账户 ada" in messenger.said()[-1] and "解绑" in messenger.said()[-1]
    assert store.binding(subject())["credential"] == HANDED["access_token"]
    assert store.pending(subject()) is None and messenger.notices == []


def test_another_senders_digits_are_that_senders_own_business(world):
    channel, launchpad, messenger, store = world
    launchpad.answers[("POST", "/v1/channel/bindings")] = (200, REQUEST)
    channel.on_event(message("绑定"))                 # the first sender waits for a number
    channel.on_event(message("482913", open_id="ou_second002"))
    # nothing is handed in for anybody: the second sender gets a request of its own
    assert launchpad.paths() == ["/v1/channel/bindings", "/v1/channel/bindings"]
    assert launchpad.calls[-1]["body"] == {"sender": subject("ou_second002")}
    assert store.binding(subject()) is None and store.binding(subject("ou_second002")) is None


@pytest.mark.parametrize(("answer", "said", "kept"), [
    ((403, {"code": "channel.number_wrong", "detail": {"tries": 3}}),
     texts.NUMBER_WRONG.format(tries=3), True),
    ((202, {"status": "awaiting_number"}), texts.NOT_CONFIRMED, True),
    ((202, {"status": "pending"}), texts.NOT_CONFIRMED, True),
    ((0, {}), texts.UNAVAILABLE, True),
    # the back end failing, busy or answering something unknown says nothing about the
    # request: the person entered a password for it, it is not thrown away
    ((500, {}), texts.UNAVAILABLE, True), ((503, {"code": "x"}), texts.UNAVAILABLE, True),
    ((429, {"code": "api.rate_limited"}), texts.UNAVAILABLE, True),
    ((401, {"code": "channel.invalid_key"}), texts.UNAVAILABLE, True),
    ((422, {"code": "channel.number_malformed"}), texts.NUMBER_FORMAT, True),
    ((410, {"code": "pairing.denied"}), texts.REQUEST_OVER, False),
    ((404, {"code": "pairing.not_found"}), texts.REQUEST_OVER, False),
    ((403, {"code": "channel.sender_mismatch"}), texts.REQUEST_OVER, False),
])
def test_what_a_number_that_binds_nothing_is_answered_with(world, answer, said, kept):
    channel, launchpad, messenger, store = world
    launchpad.answers[("POST", "/v1/channel/bindings")] = (200, REQUEST)
    launchpad.answers[("POST", "/v1/channel/bindings/token")] = answer
    channel.on_event(message("绑定"))
    channel.on_event(message("111111"))
    assert messenger.said()[-1] == said
    assert store.binding(subject()) is None
    assert (store.pending(subject()) is not None) is kept


def test_the_senders_the_back_end_names_are_told_and_nobody_else(world):
    channel, launchpad, messenger, store = world
    bind(world, "ou_second002", {**HANDED, "credential_id": "c-0"})    # an earlier binding here
    named = [subject("ou_second002"), f"{APP}:another:ou_x", "cli_other:t:ou_y", 7,
             subject(),                                   # the sender who has just bound
             subject(""), subject("ou_x:extra"), subject("ou x"), subject("ou_é"),
             subject("ou_second002")]                     # named twice
    bind(world, handed={**HANDED, "replaced": named})
    # only well-formed senders of this application and organization, once each, by the id
    # after that prefix — and never the one this binding is for
    assert [open_id for open_id, _text, _uuid in messenger.notices] == ["ou_second002"]
    assert {text for _id, text, _uuid in messenger.notices} == {texts.REPLACED}
    assert "ada" not in texts.REPLACED                   # fixed: no name, no data
    assert store.binding(subject("ou_second002")) is None   # and its credential is dropped here
    assert store.binding(subject()) is not None          # the new binding stands


@pytest.mark.parametrize(("typed", "handed_in"), [
    ("482913", "482913"), ("  482913 ", "482913"),
    ("４８２９１３", "482913"),          # an input method in full-width mode
    ("48291３", "482913"),
    ("٤٨٢٩١٣", None), ("১২৩৪৫৬", None),   # another script's digits are not the number
    ("4829134", None), ("48291a", None), ("482 913", None),
])
def test_which_text_is_taken_for_the_number(world, typed, handed_in):
    channel, launchpad, messenger, store = world
    launchpad.answers[("POST", "/v1/channel/bindings")] = (200, REQUEST)
    launchpad.answers[("POST", "/v1/channel/bindings/token")] = (200, HANDED)
    channel.on_event(message("绑定"))
    channel.on_event(message(typed))
    sent = [c["body"]["number"] for c in launchpad.calls
            if c["path"] == "/v1/channel/bindings/token"]
    assert sent == ([handed_in] if handed_in else [])
    if handed_in is None:
        # the instructions again, with the same code: the request is not replaced
        assert "BCDFG-HJKLM" in messenger.said()[-1] and store.pending(subject()) is not None
        assert launchpad.paths().count("/v1/channel/bindings") == 1


# ─── the turn ────────────────────────────────────────────────────────────────────────


def turn_answers(launchpad, invoke=(200, {"text": "42", "session_id": "s-1"}), me=(200, {})):
    launchpad.answers[("POST", f"/v1/agents/{AGENT}/invoke")] = invoke
    launchpad.answers[("GET", "/v1/me")] = me


def test_a_bound_senders_question_is_asked_as_that_person_and_answered_in_reply(world):
    channel, launchpad, messenger, store = world
    bind(world)
    turn_answers(launchpad)
    event = message("revenue by region")
    channel.on_event(event)
    invoke, again = launchpad.calls[-2:]
    assert invoke["path"] == f"/v1/agents/{AGENT}/invoke"
    assert invoke["body"] == {"prompt": "revenue by region"}
    assert invoke["credential"] == HANDED["access_token"] and invoke["subject"] == subject()
    # asked about once more before the answer leaves
    assert (again["method"], again["path"], again["subject"]) == ("GET", "/v1/me", subject())
    assert messenger.replies[-1] == (event.message_id, "42", _uuid(event.message_id, "answer"))
    assert messenger.notices == []                       # an answer is only ever a reply
    channel.on_event(message("and by quarter"))
    assert launchpad.calls[-2]["body"] == {"prompt": "and by quarter", "session_id": "s-1"}
    channel.on_event(message("新对话"))
    channel.on_event(message("again"))
    assert "session_id" not in launchpad.calls[-2]["body"]
    assert store.binding(subject())["session_id"] == "s-1"


def test_a_binding_that_ended_while_the_turn_ran_gets_no_answer(world):
    channel, launchpad, messenger, store = world
    bind(world)
    turn_answers(launchpad, me=(401, {"code": "auth.invalid_token"}))
    channel.on_event(message())
    assert messenger.said()[-1] == texts.ENDED and "42" not in messenger.said()
    assert store.binding(subject()) is None


@pytest.mark.parametrize("me", [(429, {"code": "api.rate_limited"}), (0, {}), (500, {}),
                                (403, {"code": "channel.sender_mismatch"})])
def test_an_answer_whose_binding_cannot_be_confirmed_is_held_and_the_binding_kept(world, me):
    """Before the answer goes out the back end is asked whether the credential still
    stands. Busy, unreachable or failing is not "the binding ended": the answer is not
    sent — nobody confirmed — and the person does not have to bind again."""
    channel, launchpad, messenger, store = world
    bind(world)
    turn_answers(launchpad, me=me)
    channel.on_event(message())
    assert messenger.said()[-1] == texts.ANSWER_HELD and "42" not in messenger.said()
    assert store.binding(subject()) is not None
    assert launchpad.paths().count("/v1/me") == 3 and channel.slept == [1, 2]


def test_a_back_end_that_answers_the_second_time_confirms_the_binding(world):
    channel, launchpad, messenger, store = world
    bind(world)
    answers = iter([(429, {"code": "api.rate_limited"}), (200, {})])
    turn_answers(launchpad, me=lambda *_: next(answers))
    channel.on_event(message())
    assert messenger.said()[-1] == "42" and channel.slept == [1]


@pytest.mark.parametrize("logout", [(0, {}), (500, {}), (429, {"code": "api.rate_limited"}),
                                    (403, {"code": "channel.sender_mismatch"})])
def test_unbinding_the_back_end_did_not_answer_is_not_called_unbound(world, logout):
    """The credential is still in the ledger and on the API access page: saying "unbound"
    and dropping the only copy of it would leave a binding nobody can use or end from the
    chat. It is kept, so that unbinding can be sent again."""
    channel, launchpad, messenger, store = world
    bind(world)
    launchpad.answers[("POST", "/v1/auth/logout")] = logout
    channel.on_event(message("解绑"))
    assert messenger.said()[-1] == texts.UNBIND_FAILED
    assert store.binding(subject()) is not None
    assert launchpad.paths().count("/v1/auth/logout") == 3 and channel.slept == [1, 2]
    launchpad.answers[("POST", "/v1/auth/logout")] = (200, {"ended": True})
    channel.on_event(message("解绑"))
    assert messenger.said()[-1] == texts.UNBOUND and store.binding(subject()) is None


def test_unbinding_a_credential_that_is_over_already_is_unbound(world):
    channel, launchpad, messenger, store = world
    bind(world)
    launchpad.answers[("POST", "/v1/auth/logout")] = (401, {"code": "auth.invalid_token"})
    channel.on_event(message("解绑"))
    assert messenger.said()[-1] == texts.UNBOUND and store.binding(subject()) is None
    assert channel.slept == []


@pytest.mark.parametrize(("invoke", "said", "forgotten"), [
    ((401, {"code": "auth.invalid_token"}), texts.ENDED, True),
    ((429, {"code": "api.rate_limited"}), texts.BUSY, False),
    ((0, {}), texts.UNAVAILABLE, False),
    ((403, {"code": "channel.sender_mismatch"}),
     texts.FAILED.format(code="channel.sender_mismatch"), False),
    ((404, {"code": "agent.not_found"}), texts.FAILED.format(code="agent.not_found"), False),
    ((503, {"code": "agent.runtime_starting"}),
     texts.FAILED.format(code="agent.runtime_starting"), False),
])
def test_a_turn_that_did_not_answer_says_so_and_sends_no_data(world, invoke, said, forgotten):
    channel, launchpad, messenger, store = world
    bind(world)
    turn_answers(launchpad, invoke=invoke)
    channel.on_event(message())
    assert messenger.said()[-1] == said
    assert (store.binding(subject()) is None) is forgotten
    assert launchpad.paths()[-1] != "/v1/me"             # nothing to ask about again


def test_unbinding_does_not_wait_for_the_turn_under_way_and_that_turn_is_not_answered(world):
    channel, launchpad, messenger, store = world
    bind(world)
    started, release = threading.Event(), threading.Event()

    def slow(*_):
        started.set()
        release.wait(10)
        return 200, {"text": "42", "session_id": "s-1"}

    turn_answers(launchpad, invoke=slow)
    launchpad.answers[("POST", "/v1/auth/logout")] = (200, {"ended": True})
    asking = threading.Thread(target=channel.on_event, args=(message(),))
    asking.start()
    assert started.wait(5)
    channel.on_event(message("解绑"))                     # while the turn is still running
    assert messenger.said()[-1] == texts.UNBOUND and store.binding(subject()) is None
    logout = [c for c in launchpad.calls if c["path"] == "/v1/auth/logout"]
    assert len(logout) == 1 and logout[0]["credential"] == HANDED["access_token"]
    release.set()
    asking.join(5)
    assert "42" not in messenger.said() and messenger.said()[-1] == texts.ENDED


def test_who_am_i_and_unbinding_without_a_binding(world):
    channel, launchpad, messenger, _store = world
    channel.on_event(message("解绑"))
    assert messenger.said() == [texts.NOTHING_BOUND] and launchpad.calls == []
    bind(world)
    launchpad.answers[("GET", "/v1/me")] = (200, {"username": "ada", "expires_at": "E"})
    channel.on_event(message("我是谁"))
    assert messenger.said()[-1] == texts.WHOAMI.format(username="ada", expires="E")


def test_an_answer_too_long_for_one_message_is_cut_and_says_so(world):
    channel, launchpad, messenger, _store = world
    bind(world)
    turn_answers(launchpad, invoke=(200, {"text": "x" * 40000}))
    channel.on_event(message())
    assert len(messenger.said()[-1]) == 30000 + len(texts.TRUNCATED)
    assert messenger.said()[-1].endswith(texts.TRUNCATED)
