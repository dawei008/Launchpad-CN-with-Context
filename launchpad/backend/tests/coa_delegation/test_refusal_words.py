"""What the person who asked reads when a data tool call named nobody.

When a code-package agent cannot read data, the tool's error says why — in English, inside
a collapsed tool result — and the agent's model tends to tell the person to "try again in
an authorised session", which never helps.

Three things hold, and each is driven through the real code here:

* either refusal names its reason by ONE word right after its code, early enough to survive
  the 256 characters the hub keeps of a tool's result, and then says whether asking again
  helps (``policy/interceptor/core.py``; COA's side is checked in its own package and in
  ``integration/tests/test_data_identity_refusal_words.py``);
* the console has a sentence for every such word, in both languages
  (``frontend/src/lib/data-identity.ts`` and the two catalogues);
* what reaches the console is frozen in ``tests/fixtures/data_identity_refusals.json``, which
  the console's own tests read — so a reworded refusal that the console could no longer
  recognise fails there, not in front of a person.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from app.policy.interceptor import core
from app.services import coa_delegation, policy_denials
from app.services.agentcore import runtime

BACKEND = Path(__file__).resolve().parents[2]
FRONTEND = BACKEND.parent / "frontend" / "src"
FIXTURE = BACKEND / "tests" / "fixtures" / "data_identity_refusals.json"
TOOL = "coa___query"

# every way `_coa_refuse` words a refusal: (why, what the hub stated)
WAYS = [(core.COA_NO_PRINCIPAL, None), (core.COA_NOBODY, None), (core.COA_UNREADABLE, None),
        (core.COA_NO_USER_TOKEN, core.COA_PEER), (core.COA_NO_USER_TOKEN, None),
        *[(core.COA_NO_USER_TOKEN, stated) for stated in sorted(core._COA_STATED)]]


def _hub_reasons() -> set[str]:
    return {value for name, value in vars(coa_delegation).items()
            if name.startswith("REASON_") and isinstance(value, str)}


def _as_the_console_gets_it(why: str, stated: object) -> dict[str, str]:
    """The interceptor's deny of a data call, as it travels: the JSON-RPC error's message,
    flattened by the agent's MCP client into the tool's result, bounded by the hub
    (``runtime._runtime_payload_events``), and read again for the deny frame the Chat page
    draws (``policy_denials.gateway_denial_from_tool_result``)."""
    error = core.deny_error(core.coa_refusal_text(why, stated), decision_id="dec_1",
                            stage="bt", reason_code=core.COA_IDENTITY_REQUIRED)
    frames = list(runtime._runtime_payload_events({
        "event": "tool_result", "id": "t-1", "name": TOOL, "status": "error",
        "summary": f"Tool execution failed: {error['message']}"}))
    (frame,) = [f["data"] for f in frames if f["event"] == "tool_result"]
    denied = policy_denials.gateway_denial_from_tool_result(
        frame["name"], frame["status"], frame["summary"], tool_use_id=frame["id"])
    assert denied is not None, "the hub no longer reads this as the gateway's denial"
    return {"tool_result": frame["summary"], "policy_denied_reason": denied["reason"]}


def test_every_reason_the_hub_states_has_a_word_the_person_is_told():
    assert _hub_reasons() <= set(core.COA_REASON_SENTENCES)
    # the hub's words for a person's turn are exactly the ones the interceptor repeats
    assert core._COA_STATED == _hub_reasons() - {coa_delegation.REASON_SYSTEM_TASK,
                                                coa_delegation.REASON_AGENT_TO_AGENT}


@pytest.mark.parametrize(("why", "stated"), WAYS,
                         ids=[core.coa_refusal_reason(*way) for way in WAYS])
def test_the_word_survives_the_hubs_256_characters(why, stated):
    reason = core.coa_refusal_reason(why, stated)
    got = _as_the_console_gets_it(why, stated)
    assert "…" in got["tool_result"] or reason == core.COA_REASON_NOBODY  # it IS cut short
    for text in got.values():
        lead = f"coa_identity_required: no data was read (reason: {reason})."
        assert lead in text[:runtime.TOOL_RESULT_SUMMARY_MAX_CHARS]


def test_what_reaches_the_console_is_frozen_for_its_tests():
    """``UPDATE_FIXTURES=1`` rewrites the gateway half; the ``coa`` half is COA's text and is
    checked against COA's source by the repository's own tests."""
    gateway = {core.coa_refusal_reason(*way): _as_the_console_gets_it(*way) for way in WAYS}
    assert set(gateway) == set(core.COA_REASON_SENTENCES)
    frozen = json.loads(FIXTURE.read_text())
    if os.environ.get("UPDATE_FIXTURES"):
        frozen = {**frozen, "tool": TOOL, "gateway": gateway}
        FIXTURE.write_text(json.dumps(frozen, indent=2, ensure_ascii=False) + "\n")
    assert frozen["tool"] == TOOL
    assert frozen["gateway"] == gateway
    assert set(frozen["coa"]) <= set(core.COA_REASON_SENTENCES)


def test_coas_own_refusal_is_cut_by_the_hub_and_is_not_a_policy_denial():
    """No interceptor on the gateway: COA refuses, and the tool's error is COA's text
    (``text`` — checked against COA's source by the repository's own tests). The hub keeps
    its first 256 characters and derives NO deny frame: the notice is drawn from the tool
    card's result alone."""
    frozen = json.loads(FIXTURE.read_text())
    assert frozen["coa"], "the fixture holds no refusal of COA's"
    for reason, row in frozen["coa"].items():
        frames = list(runtime._runtime_payload_events({
            "event": "tool_result", "id": "t-1", "name": TOOL, "status": "error",
            "summary": row["text"]}))
        (frame,) = [f["data"] for f in frames if f["event"] == "tool_result"]
        if os.environ.get("UPDATE_FIXTURES"):
            row["tool_result"] = frame["summary"]
        assert row["tool_result"] == frame["summary"], reason
        lead = f"coa.identity.no_user: no data was read (reason: {reason})."
        assert lead in frame["summary"][:runtime.TOOL_RESULT_SUMMARY_MAX_CHARS]
        assert policy_denials.gateway_denial_from_tool_result(
            frame["name"], frame["status"], frame["summary"], tool_use_id=frame["id"]) is None
    if os.environ.get("UPDATE_FIXTURES"):
        FIXTURE.write_text(json.dumps(frozen, indent=2, ensure_ascii=False) + "\n")


def _console_reasons() -> list[str]:
    text = (FRONTEND / "lib" / "data-identity.ts").read_text()
    body = re.search(r"export const DATA_IDENTITY_REASONS = \[(.*?)\]", text, re.S)
    assert body is not None
    return re.findall(r'"([^"]+)"', body.group(1))


@pytest.mark.parametrize("language", ["en", "zh-CN"])
def test_the_console_has_a_sentence_for_every_word(language):
    catalogue = json.loads((FRONTEND / "locales" / language / "common.json").read_text())
    sentences = catalogue["v2"]["chat"]["dataIdentity"]["reason"]
    assert set(sentences) == set(core.COA_REASON_SENTENCES) == set(_console_reasons())
    retry_helps = {"token_unavailable", "seal_unavailable", "sealed_token_unreadable"}
    again, no_use = (("again in a few minutes", "again shortly"), "will not help") \
        if language == "en" else (("过几分钟再问", "稍后再问"), "没有用")
    for reason, sentence in sentences.items():
        # the sentence a model made up, in either language
        assert "authori" not in sentence and "授权" not in sentence, reason
        if reason in retry_helps:
            assert any(word in sentence for word in again) and no_use not in sentence, reason
        elif reason not in ("system_task", "not_stated"):
            assert no_use in sentence, reason
    # say how the agent has to be published: both templates that carry the identity
    assert "Harness" in sentences["unsupported_runtime"]
    assert "Strands" in sentences["unsupported_runtime"]
