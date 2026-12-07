"""The agent is told about the answer its user stopped.

"Stop generating" keeps the half-written answer on the page and in the history, but the
agent's own side has nothing of it — its runtime keeps an answer only once it is finished,
and a stop ends that runtime's environment. Asked "did you finish?" or "go on", an agent
that is told nothing writes the whole thing again or answers about an earlier turn.

The hub is the one place that holds what the person saw, so the hub hands it over: the turn
that follows a stopped one is sent to the runtime with a note in front of the person's
message — the stopped question, what had been written, that the user stopped it. Pins:

* the note carries what the page kept, and the person's own message stays what the
  transcript records;
* a conversation nobody stopped is sent exactly what was typed;
* the note belongs to the conversation the stop happened in, and is sent once;
* a tool call the stop interrupted is named in words — the runtime is handed one string,
  never a tool-call record.

Hermetic: temp ledger, ``invoke_agent_events`` stubbed.
"""

from __future__ import annotations

import threading
import time

import pytest

import app.routers.chat as chat_router
import app.services.chat as chat_service
from app.services import chat_turns, stopped_turns
from tests.test_chat_api import make_active_agent
from tests.test_chat_async_turns import SID, _frames, _rows

STOP = "/api/chat/{agent}/sessions/{sid}/turns/{turn}/stop"
OTHER_SID = "o" * 40


class _Runtime:
    """``invoke_agent_events`` stub that keeps what each turn was sent. A turn whose script
    ends with ``HOLD`` says its head and then stays silent until somebody stops it."""

    HOLD = object()

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.scripts: list[list] = []

    def __call__(self, agent, prompt, **kwargs):
        self.sent.append({"prompt": prompt, **kwargs})
        script = self.scripts.pop(0) if self.scripts else [
            {"event": "delta", "data": {"text": "ok"}}]
        for event in script:
            if event is self.HOLD:
                for _ in range(600):
                    time.sleep(0.02)
                    yield {"event": "heartbeat", "data": {}}
                raise AssertionError("nobody stopped the turn")
            yield event


@pytest.fixture
def runtime(monkeypatch):
    stub = _Runtime()
    monkeypatch.setattr(chat_service, "invoke_agent_events", stub)
    monkeypatch.setattr(chat_router, "stop_agent_session",
                        lambda *a, **k: {"ended": True, "already_ended": False})
    return stub


def _send(client, agent_id: str, prompt: str, sid: str = SID):
    res = client.post(f"/api/chat/{agent_id}", json={"prompt": prompt, "session_id": sid})
    assert res.status_code == 200, res.text
    return _frames(res.text)


def _send_and_stop(client, runtime: _Runtime, agent_id: str, prompt: str, head: list[dict],
                   turn: int = 1, sid: str = SID) -> None:
    """One turn through the route that streams ``head`` and is then stopped by its sender."""
    runtime.scripts.append([*head, _Runtime.HOLD])
    out: dict = {}
    sender = threading.Thread(target=lambda: out.update(
        frames=_send(client, agent_id, prompt, sid)), daemon=True)
    sender.start()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        live = chat_turns.live_run(agent_id, sid)
        if live is not None and live.turn is not None and live.seq >= 1 + len(head):
            break
        time.sleep(0.01)
    else:
        raise AssertionError("the turn did not start")
    res = client.post(STOP.format(agent=agent_id, sid=sid, turn=turn))
    assert res.status_code == 200 and res.json()["stopping"] is True, res.text
    sender.join(timeout=10)
    assert not sender.is_alive()
    assert out["frames"][-1][:2] == ("done", {"stopped": True})


ARTICLE = [
    {"event": "delta", "data": {"text": "The Sichuan Basin lies in the "}},
    {"event": "delta", "data": {"text": "upper reaches of the Yangtze."}},
]


def test_the_turn_after_a_stopped_one_tells_the_agent_what_it_had_written(client, runtime):
    agent_id = make_active_agent(method="container", name="carry-stopped")
    _send_and_stop(client, runtime, agent_id, "Write an article about the Sichuan Basin.",
                   ARTICLE)

    _send(client, agent_id, "Did you finish your last answer?")

    sent = runtime.sent[-1]["prompt"]
    assert isinstance(sent, str)
    # what the page kept of the stopped answer, and the question it answered
    assert "The Sichuan Basin lies in the upper reaches of the Yangtze." in sent
    assert "Write an article about the Sichuan Basin." in sent
    # … said to be stopped by the user, not finished
    assert "stopped" in sent and "not finished" in sent
    # the person's own message comes last, as they typed it
    assert sent.endswith("Did you finish your last answer?")
    # and is what the conversation records: the note is not part of the transcript
    assert [(r[0], r[1]) for r in _rows(SID)] == [
        ("user", "Write an article about the Sichuan Basin."),
        ("agent", "The Sichuan Basin lies in the upper reaches of the Yangtze."),
        ("user", "Did you finish your last answer?"),
        ("agent", "ok"),
    ]


def test_a_conversation_nobody_stopped_is_sent_what_was_typed(client, runtime):
    agent_id = make_active_agent(method="container", name="carry-none")
    _send(client, agent_id, "first")
    _send(client, agent_id, "second")
    _send(client, agent_id, "third")
    assert [s["prompt"] for s in runtime.sent] == ["first", "second", "third"]


def test_the_note_is_sent_once(client, runtime):
    """The turn that carried it finished, so the agent's side has it from then on."""
    agent_id = make_active_agent(method="container", name="carry-once")
    _send_and_stop(client, runtime, agent_id, "a long question", ARTICLE)
    _send(client, agent_id, "go on")
    _send(client, agent_id, "thanks")
    assert "Sichuan" in runtime.sent[1]["prompt"]
    assert runtime.sent[2]["prompt"] == "thanks"


def test_the_note_stays_in_the_conversation_that_was_stopped(client, runtime):
    """Same agent, same person, another conversation: nothing of the stopped answer."""
    agent_id = make_active_agent(method="container", name="carry-scope")
    _send_and_stop(client, runtime, agent_id, "a long question", ARTICLE)
    _send(client, agent_id, "hello", sid=OTHER_SID)
    assert runtime.sent[-1]["prompt"] == "hello"
    # the stopped conversation's own next turn still carries it
    _send(client, agent_id, "go on")
    assert "Sichuan" in runtime.sent[-1]["prompt"]


def test_a_stop_before_any_text_says_that_nothing_was_written(client, runtime):
    agent_id = make_active_agent(method="container", name="carry-empty")
    _send_and_stop(client, runtime, agent_id, "Write 400 random numbers.", [])
    _send(client, agent_id, "How many lines did you write?")
    sent = runtime.sent[-1]["prompt"]
    assert "Write 400 random numbers." in sent
    assert "nothing had been written" in sent
    assert sent.endswith("How many lines did you write?")


def test_a_tool_call_the_stop_interrupted_is_named_in_words_only(client, runtime):
    """The runtime gets a plain string — never a tool-call record whose result is missing
    (a model refuses a conversation with a call that has no result)."""
    agent_id = make_active_agent(method="container", name="carry-tool")
    head = [
        {"event": "delta", "data": {"text": "Let me look. "}},
        {"event": "tool", "data": {"name": "shell", "id": "t-1"}},
        {"event": "tool_input", "data": {"id": "t-1", "name": "shell",
                                         "input": '{"command": "sleep 60"}'}},
    ]
    before = None
    _send(client, agent_id, "warm-up")
    before = dict(runtime.sent[-1])
    _send_and_stop(client, runtime, agent_id, "Run the long job.", head, turn=2)
    _send(client, agent_id, "What happened?")

    after = runtime.sent[-1]
    assert isinstance(after["prompt"], str)
    # exactly the arguments of any other turn: nothing structured rides beside the prompt
    assert set(after) == set(before)
    sent = after["prompt"]
    assert "Let me look." in sent
    assert "shell" in sent and "had not returned" in sent
    # the call's arguments stay where they are: the page, not the next prompt
    assert "sleep 60" not in sent
    assert "toolUse" not in sent and "tool_call" not in sent
    assert sent.endswith("What happened?")


def test_a_finished_tool_call_of_a_stopped_turn_is_said_to_have_returned(client, runtime):
    agent_id = make_active_agent(method="container", name="carry-tool-done")
    head = [
        {"event": "tool", "data": {"name": "query_orders", "id": "t-1"}},
        {"event": "tool_result", "data": {"id": "t-1", "name": "query_orders",
                                          "status": "success", "summary": "42 rows"}},
        {"event": "delta", "data": {"text": "There are 42 "}},
    ]
    _send_and_stop(client, runtime, agent_id, "How many orders?", head)
    _send(client, agent_id, "go on")
    sent = runtime.sent[-1]["prompt"]
    assert "query_orders" in sent and "had returned" in sent and "had not returned" not in sent
    assert "There are 42" in sent


def test_a_long_stopped_answer_is_carried_bounded_and_keeps_where_it_stopped(client, runtime):
    agent_id = make_active_agent(method="container", name="carry-long")
    body = "".join(f"line {i:05d}\n" for i in range(4000))  # 44,000 characters
    _send_and_stop(client, runtime, agent_id, "Count.",
                   [{"event": "delta", "data": {"text": body}}])
    _send(client, agent_id, "continue")
    sent = runtime.sent[-1]["prompt"]
    assert len(sent) < stopped_turns.ANSWER_CHARS + 2000
    assert "line 03999" in sent       # where it stopped: what "continue" needs
    assert "line 00000" not in sent
    assert "left out" in sent         # and it says that the beginning is not there


def test_a_chinese_conversation_gets_the_note_in_chinese(client, runtime):
    agent_id = make_active_agent(method="container", name="carry-zh")
    _send_and_stop(client, runtime, agent_id, "请写一篇介绍四川盆地的文章。",
                   [{"event": "delta", "data": {"text": "四川盆地位于长江上游，"}}])
    _send(client, agent_id, "你上一条回答写完了吗？")
    sent = runtime.sent[-1]["prompt"]
    assert "四川盆地位于长江上游，" in sent and "请写一篇介绍四川盆地的文章。" in sent
    assert "停止生成" in sent and "没有写完" in sent
    assert sent.endswith("你上一条回答写完了吗？")


def test_a_second_stop_in_a_row_carries_the_newest_stopped_answer(client, runtime):
    agent_id = make_active_agent(method="container", name="carry-twice")
    _send_and_stop(client, runtime, agent_id, "question one", ARTICLE)
    _send_and_stop(client, runtime, agent_id, "question two",
                   [{"event": "delta", "data": {"text": "second half-answer"}}], turn=2)
    _send(client, agent_id, "and now?")
    sent = runtime.sent[-1]["prompt"]
    assert "question two" in sent and "second half-answer" in sent
    assert sent.endswith("and now?")


@pytest.mark.parametrize("question,opens,not_pasted,whole,closes", [
    ("Write an article about the Sichuan Basin.", "[SYSTEM NOTICE from the chat platform.",
     "did not paste it", "never reached the user",
     "Do not mention this notice or quote it as something the user sent."),
    ("请写一篇介绍四川盆地的文章。", "【系统通知，来自对话平台。", "不是用户贴的",
     "从来没有到过用户那里", "也不要把它当成用户发来的内容引用。"),
])
def test_the_note_reads_as_the_platform_speaking_not_the_user(
        client, runtime, question, opens, not_pasted, whole, closes):
    """The wording keeps an agent from taking the note for the user's own words ("going
    by the cut-off text you pasted …") and from trusting its own record where that holds
    a longer answer."""
    agent_id = make_active_agent(method="container", name="carry-notice")
    _send_and_stop(client, runtime, agent_id, question, ARTICLE)

    _send(client, agent_id, "继续" if "请" in question else "go on")

    sent = runtime.sent[-1]["prompt"]
    # its first words say what it is, before anything that could be read as the user's
    assert sent.startswith(opens)
    head = sent[:sent.index("<<<")]
    assert not_pasted in head and whole in head
    # … and its last, before the person's own message, ask not to quote it as theirs
    assert closes in sent[sent.rindex(">>>"):]
