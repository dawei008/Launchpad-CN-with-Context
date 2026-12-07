""""Stop generating": a person can end a turn while its answer is being written.

A console turn is server-side work that outlives the browser's connection, so stopping is a
request: ``POST /api/chat/{agent_id}/sessions/{session_id}/turns/{turn}/stop``. Pins:

* the turn ends with ``done {stopped: true}`` — what had streamed is kept as the answer row
  (flagged ``stopped``), the claim is released, the producer is closed (so whatever the turn
  held is let go), and the next turn of the same session starts;
* the read the driver is blocked in is ended at once (a runtime that sends nothing for
  minutes does not keep the turn alive) — against a real socket too;
* a turn that already ended is not an error; only the turn's sender may stop it.

Hermetic: temp ledger, ``invoke_agent_events`` stubbed, one loopback socket.
"""

from __future__ import annotations

import socket
import threading
import time
from types import SimpleNamespace

import pytest
import urllib3
from botocore.response import StreamingBody

import app.routers.chat as chat_router
import app.services.chat as chat_service
from app.core.errors import AppError
from app.core.route_policy import BUSINESS_USER_WRITES, MEMBER, ROUTE_POLICY
from app.services import chat_turns, turn_stop
from app.services.agentcore import runtime as rt
from tests.test_chat_api import make_active_agent
from tests.test_chat_async_turns import (
    SID,
    _frames,
    _log,
    _rows,
    _session,
    _start,
    _wait_finished,
)

STOP = "/api/chat/{agent}/sessions/{sid}/turns/{turn}/stop"


class _Silent:
    """A runtime that answered a little and then says nothing: the producer registers its
    response with the turn's switch exactly as ``stream_runtime_events`` does, and what a
    reader gets from a connection that was shut is an error."""

    def __init__(self, head: list[dict]) -> None:
        self.head = head
        self.closed = threading.Event()   # the response was ended early
        self.unwound = threading.Event()  # the producer's own ``finally`` ran

    def __call__(self, *_a, **_k):
        try:
            yield from self.head
            with turn_stop.closes(SimpleNamespace(close=self.closed.set)):
                if not self.closed.wait(timeout=30):
                    raise AssertionError("nobody ended the read")
            raise ConnectionError("the peer closed the connection")
        finally:
            self.unwound.set()


def _until_turn(live: chat_turns.ChatLiveTurn, seq: int) -> None:
    deadline = time.monotonic() + 5
    while (live.turn is None or live.seq < seq) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert live.turn is not None and live.seq >= seq


HEAD = [
    {"event": "delta", "data": {"text": "The first part "}},
    {"event": "delta", "data": {"text": "of a long answer"}},
]


def test_stop_ends_the_turn_keeps_what_streamed_and_frees_the_session(client, monkeypatch):
    agent_id = make_active_agent(method="container", name="chat-stop")
    silent = _Silent(HEAD)
    monkeypatch.setattr(chat_service, "invoke_agent_events", silent)
    live = _start(agent_id, SID)
    _until_turn(live, 3)  # meta + two deltas

    started = time.monotonic()
    res = client.post(STOP.format(agent=agent_id, sid=SID, turn=1))
    assert res.status_code == 200, res.text
    assert res.json() == {"session_id": SID, "turn": 1, "stopping": True}
    _wait_finished(agent_id, SID, timeout=5)
    assert time.monotonic() - started < 5  # not the 30 s the runtime would have stayed silent
    assert silent.closed.is_set() and silent.unwound.is_set()

    # the turn's log ends with the stop — never with the error the closed read produced
    log = _log(agent_id, SID)
    assert [e for e, _s, _d in log] == ["meta", "delta", "delta", "done"]
    assert log[-1][2] == {"stopped": True}
    # what had streamed is the answer, and the history says it was stopped
    assert [(r[0], r[1]) for r in _rows(SID)] == [
        ("user", "hi"), ("agent", "The first part of a long answer")]
    history = client.get(f"/api/chat/{agent_id}/history", params={"session_id": SID}).json()
    assert history["live_turn"] is None
    assert [(m["role"], m.get("stopped")) for m in history["messages"]] == [
        ("user", None), ("agent", True)]
    # nothing half-done: the claim is gone and the next turn of the session starts
    row = _session(agent_id, SID)
    assert row.active_turn is None and row.active_turn_token is None and row.ended_at is None
    monkeypatch.setattr(chat_service, "invoke_agent_events",
                        lambda *a, **k: iter([{"event": "delta", "data": {"text": "next"}}]))
    again = client.post(f"/api/chat/{agent_id}", json={"prompt": "go on", "session_id": SID})
    assert again.status_code == 200, again.text
    frames = _frames(again.text)
    assert frames[0][1]["turn"] == 2 and frames[-1][0] == "done"
    assert "stopped" not in frames[-1][1]


def _post_in_background(client, agent_id: str) -> tuple[threading.Thread, dict]:
    """A turn sent through the route, its response read on another thread; returns once
    the turn has streamed its head (meta + two deltas)."""
    out: dict = {}
    sender = threading.Thread(target=lambda: out.update(res=client.post(
        f"/api/chat/{agent_id}", json={"prompt": "hi", "session_id": SID})), daemon=True)
    sender.start()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        live = chat_turns.live_run(agent_id, SID)
        if live is not None and live.turn is not None and live.seq >= 3:
            return sender, out
        time.sleep(0.01)
    raise AssertionError("the turn did not start")


class _Ending:
    """``stop_agent_session`` stand-in that takes as long as the test says (ending a
    runtime session's environment takes 6–13 s) and writes down what was true while it
    ran."""

    made: list[_Ending] = []

    def __init__(self, journal: list[str] | None = None, hold: bool = True) -> None:
        self.journal = journal if journal is not None else []
        self.entered = threading.Event()
        self.release = threading.Event()
        if not hold:
            self.release.set()
        self.seen: list[dict] = []
        self.running = 0
        _Ending.made.append(self)


    def __call__(self, agent, session_id, workspace=None):
        row = _session(agent.id, session_id)
        self.seen.append({
            "agent": agent.id, "session": session_id,
            "claim_held": row.active_turn is not None,
            "terminal_logged": any(e == "done" for e, _s, _d in _log(agent.id, session_id)),
        })
        self.journal.append("ending begins")
        self.running += 1
        self.entered.set()
        try:
            if not self.release.wait(timeout=30):
                raise AssertionError("the test never let the environment end")
        finally:
            self.running -= 1
            self.journal.append("ending over")
        return {"ended": True, "already_ended": False}


@pytest.fixture(autouse=True)
def endings_are_over_when_a_test_is(monkeypatch):
    """Every ending a stop announced is over when its test is — one left in flight would
    hold that conversation's next turn. The bound of that wait is short here, so a turn
    held by mistake is refused within the test instead of two minutes later; and a test
    that failed half-way lets its held ending go, so the next test does not wait for it."""
    monkeypatch.setattr(chat_turns, "STOP_SETTLE_S", 3.0)
    yield
    for ending in _Ending.made:
        ending.release.set()
    _Ending.made.clear()
    deadline = time.monotonic() + 5
    while chat_turns._ENDINGS._counts and time.monotonic() < deadline:
        time.sleep(0.01)
    left = dict(chat_turns._ENDINGS._counts)
    chat_turns._ENDINGS._counts.clear()
    assert not left, f"endings still in flight after the test: {left}"


class _Scripted:
    """``invoke_agent_events`` stand-in: turn by turn, either the silent runtime of a turn
    that will be stopped or a short answer — and a journal line when the runtime is CALLED,
    with whether an environment was being ended at that moment."""

    def __init__(self, ending: _Ending, turns: list) -> None:
        self.ending = ending
        self.turns = list(turns)
        self.calls = 0
        self.called_during_an_ending = 0

    def __call__(self, *a, **k):
        self.calls += 1
        self.called_during_an_ending += 1 if self.ending.running else 0
        self.ending.journal.append(f"runtime called (turn {self.calls})")
        script = self.turns.pop(0) if self.turns else "answer"
        if isinstance(script, _Silent):
            yield from script(*a, **k)
        else:
            yield {"event": "delta", "data": {"text": script}}


def _post_later(client, agent_id: str, prompt: str = "go on") -> tuple[threading.Thread, dict]:
    out: dict = {}
    sender = threading.Thread(target=lambda: out.update(res=client.post(
        f"/api/chat/{agent_id}", json={"prompt": prompt, "session_id": SID})), daemon=True)
    sender.start()
    return sender, out


def _until(condition, what: str, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.01)
    raise AssertionError(f"timed out waiting for: {what}")


def test_a_stopped_turn_is_over_at_once_and_its_environment_is_ended_after_it(
    client, monkeypatch
):
    """Closing the response does not stop the agent: the AgentCore SDK runs an entrypoint
    to its end whoever is still reading (measured, bedrock-agentcore 1.17.0) — the model
    would go on writing, tools would go on being called. So a stop also ends the runtime
    session's environment (the conversation stays; the next turn starts a fresh one).

    That takes about ten seconds, which are not the reader's to wait
    with the message box off. The turn is over for its reader as soon as the response is
    closed — the terminal event, the answer row, the claim — and the environment is ended
    after that."""
    agent_id = make_active_agent(method="container", name="chat-stop-env")
    ending = _Ending()
    silent = _Silent(HEAD)
    monkeypatch.setattr(chat_service, "invoke_agent_events", _Scripted(ending, [silent]))
    monkeypatch.setattr(chat_router, "stop_agent_session", ending)
    sender, out = _post_in_background(client, agent_id)
    assert client.post(STOP.format(agent=agent_id, sid=SID, turn=1)).json()["stopping"] is True

    # the reader has the turn's end while the environment is still being ended
    sender.join(timeout=5)
    assert not sender.is_alive()
    assert ending.entered.wait(timeout=5) and not ending.release.is_set()
    frames = _frames(out["res"].text)
    assert frames[-1][0] == "done" and frames[-1][1] == {"stopped": True}
    assert silent.unwound.is_set()  # the response was closed first
    row = _session(agent_id, SID)
    assert row.active_turn is None and row.ended_at is None
    history = client.get(f"/api/chat/{agent_id}/history", params={"session_id": SID}).json()
    assert history["live_turn"] is None
    assert [(m["role"], m.get("stopped")) for m in history["messages"]] == [
        ("user", None), ("agent", True)]
    # … and it IS ended: once, this conversation's, after the turn's end was durable
    assert ending.seen == [{"agent": agent_id, "session": SID, "claim_held": False,
                            "terminal_logged": True}]
    ending.release.set()
    _wait_finished(agent_id, SID, timeout=5)
    # a turn that ends by itself ends nothing
    again = client.post(f"/api/chat/{agent_id}", json={"prompt": "go on", "session_id": SID})
    assert _frames(again.text)[-1][0] == "done" and len(ending.seen) == 1


def test_the_ending_is_announced_before_anything_lets_a_next_turn_start(client, monkeypatch):
    """What keeps a next turn out is the announced ending, so it must be on record before
    the three things that let one start: the claim released, the live turn finished, the
    live turn dropped from the registry. Announced later, a message sent in between would
    find nothing in flight and go straight to the environment about to be ended."""
    agent_id = make_active_agent(method="container", name="chat-stop-announce")
    journal: list[str] = []

    def journalled(name, fn):
        def wrapper(*a, **k):
            journal.append(name)
            return fn(*a, **k)
        return wrapper

    monkeypatch.setattr(chat_turns._ENDINGS, "begin",
                        journalled("ending announced", chat_turns._ENDINGS.begin))
    monkeypatch.setattr(chat_turns, "_release", journalled("claim released", chat_turns._release))
    monkeypatch.setattr(chat_turns.ChatLiveTurn, "finish",
                        journalled("turn finished", chat_turns.ChatLiveTurn.finish))
    monkeypatch.setattr(chat_turns._LIVE_RUNS, "drop",
                        journalled("turn dropped", chat_turns._LIVE_RUNS.drop))
    monkeypatch.setattr(chat_router, "stop_agent_session",
                        journalled("environment ended", lambda *a, **k: {"ended": True}))
    monkeypatch.setattr(chat_service, "invoke_agent_events", _Silent(HEAD))
    sender, _out = _post_in_background(client, agent_id)
    client.post(STOP.format(agent=agent_id, sid=SID, turn=1))
    sender.join(timeout=5)
    _wait_finished(agent_id, SID, timeout=5)
    assert journal == ["ending announced", "claim released", "turn finished", "turn dropped",
                       "environment ended"]
    assert not chat_turns._ENDINGS.in_flight(chat_turns.turn_key(agent_id, SID))


def test_the_next_turn_sends_nothing_to_the_runtime_until_the_environment_is_ended(
    client, monkeypatch
):
    """The race: a message sent right after a stop must
    not reach the environment that is being ended — it would be the turn that is ended. The
    next turn is accepted at once (its row, its number, its claim) and its runtime call
    begins only when the ending has returned."""
    agent_id = make_active_agent(method="container", name="chat-stop-next-waits")
    ending = _Ending()
    runtime = _Scripted(ending, [_Silent(HEAD), "the next answer"])
    monkeypatch.setattr(chat_service, "invoke_agent_events", runtime)
    monkeypatch.setattr(chat_router, "stop_agent_session", ending)
    first, _out = _post_in_background(client, agent_id)
    assert client.post(STOP.format(agent=agent_id, sid=SID, turn=1)).json()["stopping"] is True
    first.join(timeout=5)
    assert ending.entered.wait(timeout=5)

    second, out = _post_later(client, agent_id)
    # accepted and visible as a running turn: the question is in the history, the turn has
    # its number — and the runtime has not been called
    _until(lambda: (chat_turns.live_run(agent_id, SID) or SimpleNamespace(turn=None)).turn == 2,
           "the second turn's meta")
    time.sleep(0.3)  # long enough for a turn that did not wait to have called the runtime
    assert runtime.calls == 1
    history = client.get(f"/api/chat/{agent_id}/history", params={"session_id": SID}).json()
    assert history["live_turn"]["turn"] == 2
    assert [m["text"] for m in history["messages"] if m["role"] == "user"] == ["hi", "go on"]

    ending.release.set()
    second.join(timeout=10)
    assert not second.is_alive()
    frames = _frames(out["res"].text)
    assert [f[0] for f in frames if f[0] != "heartbeat"] == ["meta", "delta", "done"]
    assert "stopped" not in frames[-1][1]
    assert ending.journal == ["runtime called (turn 1)", "ending begins", "ending over",
                              "runtime called (turn 2)"]
    assert runtime.called_during_an_ending == 0


def test_messages_sent_right_after_stops_never_meet_an_environment_being_ended(
    client, monkeypatch
):
    """The same rule under many timings: stop, send the next message at once, stop that
    one too, and so on — each ending takes a different 20–80 ms, longer than a message
    needs to reach the runtime. No runtime call may overlap an ending of its conversation,
    and every turn ends as it should."""
    agent_id = make_active_agent(method="container", name="chat-stop-race")
    journal: list[str] = []
    rounds = 12

    class _Brief(_Ending):
        def __call__(self, agent, session_id, workspace=None):
            self.journal.append("ending begins")
            self.running += 1
            try:
                time.sleep(0.02 + 0.01 * (len(self.journal) % 7))
            finally:
                self.running -= 1
                self.journal.append("ending over")
            return {"ended": True, "already_ended": False}

    ending = _Brief(journal, hold=False)
    runtime = _Scripted(ending, [_Silent(HEAD) for _ in range(rounds)] + ["the last answer"])
    monkeypatch.setattr(chat_service, "invoke_agent_events", runtime)
    monkeypatch.setattr(chat_router, "stop_agent_session", ending)
    for turn in range(1, rounds + 1):
        sender, out = _post_later(client, agent_id, prompt=f"message {turn}")
        _until(lambda turn=turn: (lambda live: live is not None and live.turn == turn
                                  and live.seq >= 3)(chat_turns.live_run(agent_id, SID)),
               f"turn {turn} streaming")
        res = client.post(STOP.format(agent=agent_id, sid=SID, turn=turn))
        assert res.json()["stopping"] is True
        sender.join(timeout=10)
        assert not sender.is_alive()
        assert _frames(out["res"].text)[-1][1] == {"stopped": True}
    last = client.post(f"/api/chat/{agent_id}", json={"prompt": "and now", "session_id": SID})
    assert _frames(last.text)[-1][0] == "done"
    _wait_finished(agent_id, SID, timeout=10)
    assert runtime.calls == rounds + 1 and runtime.called_during_an_ending == 0
    assert journal.count("ending begins") == journal.count("ending over") == rounds
    # every runtime call but the first comes after the ending of the turn before it
    for turn in range(2, rounds + 2):
        called = journal.index(f"runtime called (turn {turn})")
        assert journal[:called].count("ending over") == turn - 1


def test_a_turn_stopped_while_it_waits_ends_at_once_and_was_never_sent(client, monkeypatch):
    """The waiting turn is a turn like any other: it can be stopped, and then nothing of it
    ever reached the runtime. The turn after it waits for every ending still in flight."""
    agent_id = make_active_agent(method="container", name="chat-stop-waiting")
    ending = _Ending()
    runtime = _Scripted(ending, [_Silent(HEAD), "never sent", "the third answer"])
    monkeypatch.setattr(chat_service, "invoke_agent_events", runtime)
    monkeypatch.setattr(chat_router, "stop_agent_session", ending)
    first, _out = _post_in_background(client, agent_id)
    client.post(STOP.format(agent=agent_id, sid=SID, turn=1))
    first.join(timeout=5)
    assert ending.entered.wait(timeout=5)

    second, out = _post_later(client, agent_id)
    _until(lambda: (chat_turns.live_run(agent_id, SID) or SimpleNamespace(turn=None)).turn == 2,
           "the second turn's meta")
    assert client.post(STOP.format(agent=agent_id, sid=SID, turn=2)).json()["stopping"] is True
    second.join(timeout=5)
    assert not second.is_alive()
    assert _frames(out["res"].text)[-1][1] == {"stopped": True}
    assert runtime.calls == 1  # the second turn's runtime call never began

    third, out3 = _post_later(client, agent_id, prompt="third")
    _until(lambda: (chat_turns.live_run(agent_id, SID) or SimpleNamespace(turn=None)).turn == 3,
           "the third turn's meta")
    time.sleep(0.3)
    assert runtime.calls == 1  # two endings in flight (turn 1's and turn 2's): still held
    ending.release.set()
    third.join(timeout=10)
    assert _frames(out3["res"].text)[-1][0] == "done"
    assert runtime.calls == 2 and runtime.called_during_an_ending == 0
    assert ending.journal[-1] == "runtime called (turn 2)"  # the runtime's second call
    assert ending.journal.count("ending over") == 2


def test_a_wait_that_outlasts_its_bound_refuses_the_turn_instead_of_sending_it(
    client, monkeypatch
):
    """An ending that hangs (AWS not answering) must not let the next turn through after a
    while: the turn ends with the platform's sentence, nothing was sent, and the
    conversation takes the message again once the ending is over."""
    agent_id = make_active_agent(method="container", name="chat-stop-hangs")
    ending = _Ending()
    runtime = _Scripted(ending, [_Silent(HEAD), "after the ending"])
    monkeypatch.setattr(chat_service, "invoke_agent_events", runtime)
    monkeypatch.setattr(chat_router, "stop_agent_session", ending)
    monkeypatch.setattr(chat_turns, "STOP_SETTLE_S", 0.2)
    monkeypatch.setattr(chat_turns.live_turns, "HEARTBEAT_S", 0.05)
    first, _out = _post_in_background(client, agent_id)
    client.post(STOP.format(agent=agent_id, sid=SID, turn=1))
    first.join(timeout=5)
    assert ending.entered.wait(timeout=5)

    refused = client.post(f"/api/chat/{agent_id}", json={"prompt": "go on", "session_id": SID})
    frames = _frames(refused.text)
    assert frames[-1][0] == "error"
    assert frames[-1][1]["code"] == "chat.previous_turn_stopping"
    assert runtime.calls == 1 and not ending.release.is_set()
    assert _rows(SID)[-1][0] == "error"
    assert _session(agent_id, SID).active_turn is None

    ending.release.set()
    _wait_finished(agent_id, SID, timeout=5)
    again = client.post(f"/api/chat/{agent_id}", json={"prompt": "go on", "session_id": SID})
    assert _frames(again.text)[-1][0] == "done"
    assert runtime.calls == 2 and runtime.called_during_an_ending == 0


def test_an_ending_holds_only_its_own_conversation(client, monkeypatch):
    agent_id = make_active_agent(method="container", name="chat-stop-other")
    ending = _Ending()
    runtime = _Scripted(ending, [_Silent(HEAD), "another conversation"])
    monkeypatch.setattr(chat_service, "invoke_agent_events", runtime)
    monkeypatch.setattr(chat_router, "stop_agent_session", ending)
    first, _out = _post_in_background(client, agent_id)
    client.post(STOP.format(agent=agent_id, sid=SID, turn=1))
    first.join(timeout=5)
    assert ending.entered.wait(timeout=5)
    asked = time.monotonic()
    other = client.post(f"/api/chat/{agent_id}", json={"prompt": "hello", "session_id": "o" * 40})
    assert _frames(other.text)[-1][0] == "done" and runtime.calls == 2
    # answered while the first conversation's ending was still held, not after it
    assert time.monotonic() - asked < 2 and ending.running == 1
    ending.release.set()
    _wait_finished(agent_id, SID, timeout=5)


@pytest.mark.parametrize("failure", [
    RuntimeError("the data plane did not answer"),
    AppError("chat.session_stop_unsupported", "no runtime session to stop", status_code=409),
])
def test_a_runtime_that_cannot_be_ended_does_not_keep_the_turn_from_stopping(
    client, monkeypatch, failure
):
    """Ending the environment is best effort (an imported Harness has no such operation; AWS
    may refuse): the turn still stops, the transcript and the claim are still settled, and
    what AWS said goes to the log, not to the person."""
    agent_id = make_active_agent(method="container", name="chat-stop-env-fails")
    monkeypatch.setattr(chat_service, "invoke_agent_events", _Silent(HEAD))

    def refuse(*_a, **_k):
        raise failure

    monkeypatch.setattr(chat_router, "stop_agent_session", refuse)
    sender, out = _post_in_background(client, agent_id)
    assert client.post(STOP.format(agent=agent_id, sid=SID, turn=1)).status_code == 200
    sender.join(timeout=10)
    assert not sender.is_alive()
    assert _frames(out["res"].text)[-1][1] == {"stopped": True}
    assert "did not answer" not in out["res"].text
    row = _session(agent_id, SID)
    assert row.active_turn is None and row.ended_at is None
    # … and the conversation is not held by an ending that failed: the next turn is sent
    _wait_finished(agent_id, SID, timeout=5)
    monkeypatch.setattr(chat_service, "invoke_agent_events", lambda *a, **k: iter(HEAD))
    again = client.post(f"/api/chat/{agent_id}", json={"prompt": "go on", "session_id": SID})
    assert _frames(again.text)[-1][0] == "done"


def test_a_stop_before_any_text_leaves_a_marked_row(client, monkeypatch):
    """Stopped while the model was still thinking: there is no bubble to keep, so one empty
    answer row carries the mark — the thread shows that the turn was stopped, not nothing."""
    agent_id = make_active_agent(method="container", name="chat-stop-early")
    monkeypatch.setattr(chat_service, "invoke_agent_events", _Silent([]))
    live = _start(agent_id, SID)
    _until_turn(live, 1)
    assert client.post(STOP.format(agent=agent_id, sid=SID, turn=1)).status_code == 200
    _wait_finished(agent_id, SID, timeout=5)
    history = client.get(f"/api/chat/{agent_id}/history", params={"session_id": SID}).json()
    assert [(m["role"], m["text"], m.get("stopped")) for m in history["messages"]] == [
        ("user", "hi", None), ("agent", "", True)]


def test_a_stop_takes_effect_at_the_next_event_of_a_producer_that_registers_nothing(
    client, monkeypatch
):
    """The buffered methods and a scripted producer have no response to end; the driver
    still stops at the next thing the producer says (a keep-alive counts)."""
    agent_id = make_active_agent(method="container", name="chat-stop-beat")
    finished = threading.Event()

    def beating(*_a, **_k):
        try:
            yield {"event": "delta", "data": {"text": "partial"}}
            for _ in range(600):
                time.sleep(0.05)
                yield {"event": "heartbeat", "data": {}}
            yield {"event": "delta", "data": {"text": " — never reached"}}
        finally:
            finished.set()

    monkeypatch.setattr(chat_service, "invoke_agent_events", beating)
    live = _start(agent_id, SID)
    _until_turn(live, 2)
    assert client.post(STOP.format(agent=agent_id, sid=SID, turn=1)).json()["stopping"] is True
    _wait_finished(agent_id, SID, timeout=5)
    assert finished.is_set()  # the producer was closed, not abandoned
    assert [(r[0], r[1]) for r in _rows(SID)] == [("user", "hi"), ("agent", "partial")]
    assert _log(agent_id, SID)[-1][2] == {"stopped": True}


def test_stopping_a_turn_that_already_ended_is_not_an_error(client, monkeypatch):
    agent_id = make_active_agent(method="container", name="chat-stop-late")
    monkeypatch.setattr(chat_service, "invoke_agent_events", lambda *a, **k: iter(HEAD))
    res = client.post(f"/api/chat/{agent_id}", json={"prompt": "q", "session_id": SID})
    assert _frames(res.text)[-1][0] == "done"
    res = client.post(STOP.format(agent=agent_id, sid=SID, turn=1))
    assert res.status_code == 200 and res.json() == {
        "session_id": SID, "turn": 1, "stopping": False}
    # the finished answer is not re-labelled
    history = client.get(f"/api/chat/{agent_id}/history", params={"session_id": SID}).json()
    assert all("stopped" not in m for m in history["messages"])


def test_stop_refusals(client, monkeypatch):
    agent_id = make_active_agent(method="container", name="chat-stop-404")
    monkeypatch.setattr(chat_service, "invoke_agent_events", lambda *a, **k: iter(HEAD))
    client.post(f"/api/chat/{agent_id}", json={"prompt": "q", "session_id": SID})
    res = client.post(STOP.format(agent=agent_id, sid="u" * 40, turn=1))
    assert res.status_code == 404 and res.json()["code"] == "chat.session_not_found"
    res = client.post(STOP.format(agent=agent_id, sid=SID, turn=7))
    assert res.status_code == 404 and res.json()["code"] == "chat.turn_not_found"
    res = client.post(STOP.format(agent="nope", sid=SID, turn=1))
    assert res.status_code == 404 and res.json()["code"] == "agent.not_found"


def test_only_the_sender_stops_a_turn(client, monkeypatch):
    """The reattach rule (`chat_turns.require_turn`): somebody who may read the session but
    did not send the turn — an administrator looking at a member's — does not stop it."""
    agent_id = make_active_agent(method="container", name="chat-stop-owner")
    silent = _Silent(HEAD)
    monkeypatch.setattr(chat_service, "invoke_agent_events", silent)
    live = _start(agent_id, SID)
    _until_turn(live, 3)
    live.username = "somebody-else"  # the turn's sender, as the driver recorded it
    res = client.post(STOP.format(agent=agent_id, sid=SID, turn=1))
    assert res.status_code == 409 and res.json()["code"] == "chat.turn_not_yours"
    assert not live.stop.requested
    live.username = "river"
    assert client.post(STOP.format(agent=agent_id, sid=SID, turn=1)).status_code == 200
    _wait_finished(agent_id, SID, timeout=5)


def test_stopping_is_what_a_business_user_may_do():
    key = ("POST", "/api/chat/{agent_id}/sessions/{session_id}/turns/{turn}/stop")
    assert ROUTE_POLICY[key] == MEMBER and key in BUSINESS_USER_WRITES


# --- the read that is ended ---------------------------------------------------------------


def test_a_stop_ends_the_read_of_a_real_connection_that_went_silent():
    """botocore's ``StreamingBody`` over urllib3, as ``invoke_agent_runtime`` returns it: a
    server sends one SSE line and then nothing. ``close()`` from a second thread would not
    wake the reader; the switch does, within the second."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    served: list[socket.socket] = []

    def serve() -> None:
        conn, _ = server.accept()
        served.append(conn)
        conn.recv(65536)
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                     b"Transfer-Encoding: chunked\r\n\r\n")
        # the reader takes the stream in small pieces (`SSE_READ_CHUNK_BYTES`): a comment
        # line after the event carries the event's own line past a piece boundary
        line = b'data: {"event": "delta", "text": "one"}\n\n' + b": " + b"-" * 64 + b"\n"
        conn.sendall(f"{len(line):x}\r\n".encode() + line + b"\r\n")
        # … and then silence: the connection stays open

    threading.Thread(target=serve, daemon=True).start()
    pool = urllib3.PoolManager()
    try:
        raw = pool.urlopen("GET", f"http://127.0.0.1:{port}/", preload_content=False,
                           timeout=urllib3.Timeout(connect=5, read=60), retries=False)
        body = StreamingBody(raw, None)
        switch = turn_stop.StopSwitch()
        got: list[bytes] = []
        outcome: list[str] = []

        def read() -> None:
            with turn_stop.bound(switch), turn_stop.closes(body):
                try:
                    for line in body.iter_lines(chunk_size=rt.SSE_READ_CHUNK_BYTES):
                        got.append(line)
                    outcome.append("ended")
                except Exception as exc:  # noqa: BLE001 — either way the read is over
                    outcome.append(type(exc).__name__)

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        deadline = time.monotonic() + 5
        while not got and time.monotonic() < deadline:
            time.sleep(0.01)
        assert got and got[0].startswith(b"data:")
        assert reader.is_alive()  # blocked on the silent connection
        asked = time.monotonic()
        assert switch.request() is True
        reader.join(timeout=3)
        assert not reader.is_alive(), "the stop did not end the blocked read"
        # … and at once: `close()` from here would itself wait for the reader's lock until
        # the read timed out (60 s above), with the person's request hanging meanwhile
        assert time.monotonic() - asked < 3
        assert outcome  # the reader unwound on its own thread
        assert switch.request() is False  # a repeat changes nothing
    finally:
        pool.clear()
        for conn in served:
            conn.close()
        server.close()


def test_the_runtime_stream_registers_its_response_with_the_turns_switch():
    """`stream_runtime_events` is where a turn's response is opened: inside a stoppable turn
    its body is ended by the switch; outside one (no switch bound) nothing is registered."""

    class Body:
        def __init__(self) -> None:
            self.shut = threading.Event()
            self.closed = False

        def iter_lines(self, chunk_size=None):
            yield b'data: {"event": "delta", "text": "one"}'
            yield b""
            if not self.shut.wait(timeout=30):
                raise AssertionError("nobody ended the read")
            raise ConnectionError("shut")

        def close(self) -> None:
            self.closed = True
            self.shut.set()

    body = Body()
    client = SimpleNamespace(invoke_agent_runtime=lambda **_k: {
        "response": body, "contentType": "text/event-stream"})
    switch = turn_stop.StopSwitch()
    seen: list[str] = []
    errors: list[str] = []

    def drive() -> None:
        with turn_stop.bound(switch):
            try:
                for event in rt.stream_runtime_events(
                        client, "arn:aws-cn:bedrock-agentcore:cn-northwest-1:1:runtime/x",
                        "q", "s" * 40, actor_id="a__river"):
                    seen.append(event["event"])
            except ConnectionError as exc:
                errors.append(str(exc))

    thread = threading.Thread(target=drive, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not seen and time.monotonic() < deadline:
        time.sleep(0.01)
    assert seen == ["delta"] and thread.is_alive()
    switch.request()
    thread.join(timeout=3)
    assert not thread.is_alive() and errors == ["shut"] and body.closed


@pytest.mark.parametrize("flipped_first", [True, False])
def test_a_switch_flipped_before_the_response_opened_ends_it_at_once(flipped_first):
    switch = turn_stop.StopSwitch()
    ended = threading.Event()
    if flipped_first:
        switch.request()
    with switch.ending(ended.set):
        assert ended.is_set() is flipped_first
        if not flipped_first:
            switch.request()
            assert ended.is_set()
