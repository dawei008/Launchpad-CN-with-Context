"""What a program's pairing may call itself (`docs/cn/interfaces/channels.md` §3.1).

A program's pairing is confirmed without the number a binding needs and its credential
reaches every Agent its person sees, so it may not read like a chat channel or its bot on
the page where it is confirmed. The names below were tried against the first form of the
rule, which let many of them through (52 names, 9 machine names, and a few more): the rule
is held to this list.
"""

from __future__ import annotations

import pytest

from app.services import channels
from tests.api_access.conftest import approve, poll, start
from tests.channels.conftest import PAGE, WS, bearer, channel, credentials, rows, signed_in

CHARACTERS = "pairing.name_characters"
RESERVED = "pairing.name_reserved"

# (label, the name, what the pairing request is answered) — the channel is "数据助手"
NAMES = [
    # the plain cases
    ("base-word", "飞书机器人", RESERVED), ("base-channel", "数据助手", RESERVED),
    # case, width, spacing, punctuation: folded or dropped before the comparison
    ("fullwidth", "ＦＥＩＳＨＵ", RESERVED), ("spaced", "飞 书", RESERVED),
    ("punct", "飞-书", RESERVED), ("underscore", "飞_书", RESERVED),
    ("middot", "飞·书", RESERVED),
    ("math-bold", "\U0001d40b\U0001d41a\U0001d42b\U0001d424", RESERVED),
    ("circled", "ⓛⓐⓡⓚ", RESERVED),
    ("kangxi-ren", "机器\u2f08", RESERVED),
    # characters nobody sees and the page does not show: dropped before the comparison
    ("zwsp", "飞\u200b书", RESERVED), ("zwj", "机\u200d器\u200d人", RESERVED),
    ("wj", "飞\u2060书", RESERVED), ("bom", "飞\ufeff书", RESERVED),
    ("soft-hyphen", "fei\xadshu", RESERVED),
    # invisible LETTERS (Unicode calls the Hangul fillers letters)
    ("hangul-filler-3164", "飞\u3164书", CHARACTERS),
    ("hangul-jungseong-1160", "飞\u1160书", CHARACTERS),
    ("hangul-choseong-115f", "机\u115f器人", CHARACTERS),
    ("halfwidth-filler-ffa0", "飞\uffa0书", CHARACTERS),
    ("filler-in-channel-name", "数据\u1160助手", CHARACTERS),
    # simplified and traditional mixed, variant and look-alike characters of the words
    ("mixed-trad-1", "飞書", RESERVED), ("mixed-trad-2", "飛书", RESERVED),
    ("mixed-robot-1", "機器人", RESERVED), ("mixed-robot-2", "机器入", RESERVED),
    ("mixed-robot-3", "機器\u2f08", RESERVED), ("variant-qi", "机噐人", RESERVED),
    ("mixed-robot-4", "機器入", RESERVED), ("jiqi-ren-trad-mix", "机器亻", RESERVED),
    # other scripts that look like Latin
    ("cyrillic-e", "F\u0435ishu", CHARACTERS), ("cyrillic-a", "L\u0430rk", CHARACTERS),
    ("greek-o", "r\u03bfbot", CHARACTERS), ("accent", "Feíshu", CHARACTERS),
    # ASCII look-alikes
    ("ascii-l-for-i", "FElSHU", RESERVED), ("ascii-I-for-l", "Iark", RESERVED),
    ("digit-1", "Fe1shu", RESERVED), ("zero-o", "r0bot", RESERVED),
    # the whole-word rule, written around: letters apart, the word split, capitals glued on
    ("letters-apart", "l a r k", RESERVED), ("letters-apart-2", "L-A-R-K 助手", RESERVED),
    ("word-split", "la rk", RESERVED), ("caps-glued", "LARKhelper", RESERVED),
    # two more look-alike characters of the reserved words
    ("variant-ren-2", "机器亽", RESERVED), ("variant-ji", "杋器人", RESERVED),
    # what else people call a bot
    ("bot", "数据Bot", RESERVED), ("bot-2", "FS Bot", RESERVED), ("pinyin", "Fei Shu", RESERVED),
    ("chatbot", "chatbot", RESERVED),
    # near the channel's name: its name with a suffix, most of its name
    ("channel-suffix", "数据助手Pro", RESERVED), ("channel-most", "数据助", RESERVED),
    # NOT refused, and the contract says so: look-alike and traditional characters of a
    # CHANNEL's name (no general folding exists), and names that merely share a word
    ("channel-homoglyph", "数据肋手", None), ("channel-trad", "數據助手", None),
    ("channel-part", "数据", None), ("channel-one-char", "手", None),
    ("zhushou", "智能助手", None), ("ai", "AI 问答", None), ("jiqi", "机器", None),
    ("feishu-short", "飞", None),
    # NOT refused either, and said so: the word glued to other lowercase letters (nothing
    # tells `larkdata` from `skylark` but a dictionary), a word with one letter changed
    ("glued-1", "larkdata", None), ("glued-2", "mylark", None), ("one-letter", "feishv", None),
    ("clark", "Clark", None), ("clark-2", "CLARK-PC", None),
    # ordinary names
    ("ok-1", "lpapi 1.0", None), ("ok-2", "notebook", None), ("ok-3", "我的脚本", None),
    ("ok-4", "nightly-report (v2)", None), ("ok-5", "skylark-sync", None),
]

# Symbols a program sends are not shown at all (`api_access.display_text`), so they are not
# part of what a person reads: (the name, what the page shows of it)
NOT_SHOWN = [("\u2edc书", "书"), ("\U0001f175eishu", "eishu"), ("\U0001f916 helper", "helper"),
             ("lpapi\u202e 1.0", "lpapi 1.0")]

# a machine reports its own name and a person cannot always change it
HOSTS = [
    ("clark-mbp", None), ("skylark", None), ("LAPTOP-9QF3", None), ("mars", None), ("a", None),
    ("助", None), ("data-01", None), ("zhangs-MacBook-Pro.local", None),
    ("robotics-lab-3", RESERVED), ("zhang-feishu-pc", RESERVED), ("lark", RESERVED),
    ("my_lark_box", RESERVED), ("LarkBuild7", RESERVED), ("ｆｅｉｓｈｕ", RESERVED),
    ("build\u1160box", CHARACTERS), ("büro-pc", CHARACTERS),
]


@pytest.mark.parametrize("label,name,refusal", NAMES, ids=[row[0] for row in NAMES])
def test_a_programs_name(app, bot, program, label, name, refusal):
    channel()
    answer = program.post("/v1/auth/pairings", json={"client_name": name})
    if refusal is None:
        assert answer.status_code == 200, (label, answer.text)
        return
    assert answer.status_code == 422 and answer.json()["code"] == refusal, (label, answer.text)
    assert answer.json()["detail"]["field"] == "client_name"
    assert rows(channels.ApiPairing) == []


@pytest.mark.parametrize("host,refusal", HOSTS, ids=[row[0].encode("unicode_escape").decode()
                                                    for row in HOSTS])
def test_the_machine_a_program_reports(app, bot, program, host, refusal):
    channel()
    answer = program.post("/v1/auth/pairings",
                          json={"client_name": "lpapi 1.0.10", "client_host": host})
    if refusal is None:
        assert answer.status_code == 200, (host, answer.text)
        return
    assert answer.status_code == 422 and answer.json()["code"] == refusal, (host, answer.text)
    assert answer.json()["detail"]["field"] == "client_host"


def test_the_words_are_refused_where_no_channel_is_registered(app, program):
    for name in ("飞書機器人", "L\u0430rk"):   # the second holds a Cyrillic letter
        assert program.post("/v1/auth/pairings", json={"client_name": name}).status_code == 422
    assert program.post("/v1/auth/pairings", json={"client_name": "lpapi"}).status_code == 200


def test_the_refusal_says_which_field_and_why_and_names_no_channel(app, bot, program):
    channel(name="销售小助理")
    word = program.post("/v1/auth/pairings", json={"client_name": "x", "client_host": "my-bot"})
    assert word.json()["detail"] == {"field": "client_host", "why": "word", "word": "bot"}
    assert "machine name" in word.json()["message"] and "'bot'" in word.json()["message"]
    like = program.post("/v1/auth/pairings", json={"client_name": "销售小助理 2"})
    assert like.json()["detail"] == {"field": "client_name", "why": "channel"}
    # a pairing request comes from anybody: the answer does not repeat a channel's name
    assert "销售" not in like.text.replace("销售小助理 2", "")
    odd = program.post("/v1/auth/pairings", json={"client_name": "café \u1160"})
    assert odd.json()["detail"] == {"field": "client_name", "why": "characters",
                                    "characters": ["U+00E9", "U+1160"]}


def test_what_the_page_shows_is_what_was_compared(app, bot, program, browser, provider, admin):
    """Every letter and digit of a stored name is ASCII or a Chinese character: nothing on
    the confirmation page was left out of the comparison."""
    signed_in(browser, provider, admin)
    channel()
    opened_ = start(program, client_name="Nightly 报表 (v2)", client_host="build-box-3")
    shown = browser.get(f"/api/auth/pairings/{opened_['user_code']}").json()
    for text in (shown["client_name"], shown["client_host"]):
        assert all(ch.isascii() or "一" <= ch <= "鿿" for ch in text), text
    assert shown["client_name"] == "Nightly 报表 (v2)"


@pytest.mark.parametrize("name,shown", NOT_SHOWN)
def test_a_symbol_is_not_shown_so_it_is_no_part_of_the_name(app, bot, program, browser,
                                                            provider, admin, name, shown):
    signed_in(browser, provider, admin)
    channel()
    opened_ = start(program, client_name=name)
    page = browser.get(f"/api/auth/pairings/{opened_['user_code']}").json()
    assert page["client_name"] == shown


# ─── a channel registered AFTER the program's pairing was opened ─────────────────────


def test_a_pairing_named_like_a_channel_registered_since_is_not_found(browser, provider, admin,
                                                                      bot, program):
    signed_in(browser, provider, admin)
    early = start(program, client_name="数据助手", client_host="build-box-3")
    assert browser.get(f"/api/auth/pairings/{early['user_code']}").status_code == 200
    channel()   # "数据助手", registered after the pairing was opened
    for path in ("", "/approve", "/deny"):
        method = browser.get if path == "" else browser.post
        body = {"json": {"workspace_id": WS}} if path == "/approve" else {}
        refused = method(f"/api/auth/pairings/{early['user_code']}{path}", **body)
        assert refused.status_code == 404 and refused.json()["code"] == "pairing.not_found", path
    assert rows(channels.ApiPairing) == []
    assert poll(program, early["device_code"]).status_code == 404


def test_a_pairing_confirmed_before_the_channel_was_registered_hands_nothing_over(
        browser, provider, admin, bot, program):
    """Confirmed while no channel had the name, collected after one has it: no credential
    named like the bot is issued."""
    signed_in(browser, provider, admin)
    early = start(program, client_name="数据助手", client_host="build-box-3")
    back = approve(browser, provider, early["user_code"])
    assert back.headers["location"] == f"{PAGE}?view=pair&confirmed=1"
    channel()
    collected = poll(program, early["device_code"])
    assert collected.status_code == 410 and collected.json()["code"] == "pairing.denied"
    assert credentials() == []
    assert rows(channels.ApiPairing) == []


def test_a_pairing_with_another_name_is_untouched_by_a_new_channel(browser, provider, admin,
                                                                   bot, program):
    signed_in(browser, provider, admin)
    early = start(program, client_name="lpapi 1.0", client_host="build-box-3")
    channel()
    approve(browser, provider, early["user_code"])
    token = poll(program, early["device_code"]).json()["access_token"]
    assert program.get("/v1/me", headers=bearer(token)).status_code == 200


# ─── a channel's own name ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("name", ["a", "ai", "bot", "助", "x-1", "…"])
def test_a_channel_needs_a_name_long_enough_to_be_told_apart(app, name):
    """A channel's name is refused in every program's name: one of two or three letters
    would refuse a great many programs."""
    with pytest.raises(channels.AppError) as refused:
        channel(name=name)
    assert refused.value.code in ("channel.name_too_short", "channel.name_required")


@pytest.mark.parametrize("name", ["小智", "数据助手", "Data Helper", "bi-qa"])
def test_a_usual_channel_name_registers(app, name):
    assert channel(name=name)["id"]
