"""A turn sent while AgentCore replaces the agent's idle environment.

AgentCore ends a runtime session's environment after about 15 idle minutes. A turn of the
same conversation sent just after that (901–906 s after the previous one was answered,
measured) is refused about 5 s later and before any response —
`RuntimeClientError` (HTTP 424) "Received error (502) from runtime" — and the same turn sent
again 5 s later is answered.

On the methods whose entrypoint cannot have started the turn when that refusal comes
(`invoke.WAITS_FOR_ITS_RUNTIME`), the same invocation is sent again until the session's new
environment answers, inside a fixed time; every other turn, and one whose time ran out, ends
in ONE platform sentence, `agent.runtime_starting`. Nothing AWS wrote reaches the sender.

Hermetic: a scripted data plane behind the real routes and the real invoke chain; the
waits are recorded, not slept.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

import app.services.invoke as invoke_service
from app.core.db import SessionLocal
from app.models.ledger import Agent
from app.services.agentcore import runtime as rt
from app.services.turn_errors import turn_failure
from tests import accounts
from tests.test_chat_api import make_active_agent

AWS_SENTENCE = ("Received error (502) from runtime. "
                "Please check your CloudWatch logs for more information.")
#: nothing of these may reach the sender of a turn
AWS_MARKS = ("Received error", "CloudWatch", "RuntimeClientError", "An error occurred",
             "InvokeAgentRuntime", "from runtime", "arn:aws")
STARTING = {
    "code": "agent.runtime_starting",
    "message": "the agent is starting; ask again in a moment",
}
ENTRANCES = ["/v1/agents/{id}/invoke", "/api/agents/{id}/invoke",
             "/v1/agents/{id}/invoke-stream", "/api/chat/{id}"]


def _refusal(message: str = AWS_SENTENCE, *, code: str = "RuntimeClientError",
             status: int = 424) -> ClientError:
    return ClientError(
        {"Error": {"Code": code, "Message": message},
         "ResponseMetadata": {"RequestId": "0f1e2d3c-req", "HTTPStatusCode": status}},
        "InvokeAgentRuntime",
    )


class _Stream:
    def __init__(self, lines: list[bytes]) -> None:
        self.lines = lines

    def iter_lines(self, *, chunk_size=None):
        for line in self.lines:
            yield line
            yield b""

    def read(self) -> bytes:
        return b"".join(self.lines)

    def close(self) -> None:
        pass


class Plane:
    """The Runtime data plane, answering call by call what ``steps`` say (the last one for
    every call after it): ``not-ready`` is the refusal above, ``ok`` an answer."""

    def __init__(self, steps: list[str]) -> None:
        self.steps = steps
        self.calls: list[dict] = []

    def invoke_agent_runtime(self, **params):
        step = self.steps[min(len(self.calls), len(self.steps) - 1)]
        self.calls.append(params)
        if step == "not-ready":
            raise _refusal()
        if step == "runtime-500":
            raise _refusal("Received error (500) from runtime. "
                           "Please check your CloudWatch logs for more information.")
        if step == "health":
            raise _refusal("Runtime health check failed or timed out")
        if step == "throttle":
            raise _refusal("Rate exceeded", code="ThrottlingException", status=429)
        if step == "begins-then-fails":
            frame = {"error": AWS_SENTENCE, "error_type": "RuntimeClientError",
                     "message": "An error occurred during streaming"}
            return {"response": _Stream([b'data: {"event": "delta", "text": "hel"}',
                                         b"data: " + json.dumps(frame).encode()]),
                    "contentType": "text/event-stream"}
        if step == "a2a-ok":
            task = {"jsonrpc": "2.0", "id": "1", "result": {
                "kind": "message", "role": "agent", "parts": [{"kind": "text", "text": "ok"}]}}
            return {"response": _Stream([json.dumps(task).encode()])}
        assert step == "ok", step
        return {"response": _Stream([b'data: {"event": "delta", "text": "ok"}',
                                     b'data: {"event": "complete", "result": "ok"}']),
                "contentType": "text/event-stream"}


class Clock:
    """The wrapper's clock and sleep: time moves only by what is slept and by what an
    attempt is said to take (``attempt_s``, the 4–5 s AgentCore takes to refuse)."""

    def __init__(self, plane: Plane, attempt_s: float = 0.0) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []
        self.attempt_s = attempt_s
        self.started: list[float] = []  # when each invocation was sent
        inner = plane.invoke_agent_runtime

        def timed(**params):
            self.started.append(self.now)
            self.now += self.attempt_s
            return inner(**params)

        plane.invoke_agent_runtime = timed  # type: ignore[method-assign]

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def world(monkeypatch):
    def arm(steps: list[str], *, attempt_s: float = 0.0) -> tuple[Plane, Clock]:
        plane = Plane(steps)
        clock = Clock(plane, attempt_s)
        monkeypatch.setattr(invoke_service, "data_client", lambda _ws=None: plane)
        monkeypatch.setattr(rt, "_ready_clock", clock.monotonic)
        monkeypatch.setattr(rt, "_ready_sleep", clock.sleep)
        return plane, clock

    return arm


def _agent(method: str = "harness", *, a2a: bool = False, name: str = "idle") -> str:
    agent_id = make_active_agent(method=method, name=f"{name}-{method.replace('_', '-')}")
    if a2a:
        db = SessionLocal()
        try:
            row = db.get(Agent, agent_id)
            row.spec = {**(row.spec or {}), "protocol": "a2a"}
            db.commit()
        finally:
            db.close()
    return agent_id


def _send(client, route: str, agent_id: str, **body):
    headers = accounts.v1_headers() if route.startswith("/v1") else {}
    return client.post(route.format(id=agent_id), json={"prompt": "hi", **body}, headers=headers)


def _events(sse: str) -> list[tuple[str, dict]]:
    out = []
    for block in sse.split("\n\n"):
        name = next((ln[7:] for ln in block.splitlines() if ln.startswith("event: ")), None)
        data = next((ln[5:] for ln in block.splitlines() if ln.startswith("data:")), None)
        if name and data is not None:
            out.append((name, json.loads(data)))
    return out


def _told(res, route: str) -> dict:
    """What the sender reads of a failed turn: the envelope, or the stream's `error` event."""
    if route.endswith("/invoke"):
        return res.json()
    assert res.status_code == 200, res.text
    (error,) = [data for name, data in _events(res.text) if name == "error"]
    return error


def _answer(res, route: str) -> str:
    assert res.status_code == 200, res.text
    if route.endswith("/invoke"):
        return res.json()["text"]
    events = _events(res.text)
    assert [name for name, _ in events if name == "error"] == [], res.text
    return "".join(data["text"] for name, data in events if name == "delta")


def _clean(text: str) -> None:
    assert [mark for mark in AWS_MARKS if mark in text] == [], text[-600:]


# ── the turn is answered after all ──────────────────────────────────────────────────────


@pytest.mark.parametrize("method", ["harness", "zip_runtime"])
@pytest.mark.parametrize("route", ENTRANCES)
def test_a_turn_refused_before_any_answer_is_sent_again_and_answered(
    client, world, route, method
):
    """The refusal above, on every entrance: the first invocation is refused, the second —
    the same invocation — is answered, and the sender never learns there were two."""
    plane, clock = world(["not-ready", "ok"])
    res = _send(client, route, _agent(method))
    assert _answer(res, route) == "ok"
    _clean(res.text)
    first, second = plane.calls
    # the same invocation: runtime, session, body (prompt, partition, the turn's credentials)
    assert first == second
    assert clock.sleeps == [rt.NOT_READY_FIRST_PAUSE_S]


def test_the_refusals_are_waited_out_until_the_new_environment_answers(client, world):
    """What a call meets while the new environment starts: refused again, every 4–5 s."""
    plane, clock = world(["not-ready", "not-ready", "not-ready", "ok"], attempt_s=5.0)
    res = _send(client, "/api/chat/{id}", _agent())
    assert _answer(res, "/api/chat/{id}") == "ok"
    assert len(plane.calls) == 4
    assert clock.sleeps == [rt.NOT_READY_FIRST_PAUSE_S, rt.NOT_READY_BETWEEN_S,
                            rt.NOT_READY_BETWEEN_S]


def test_the_turn_is_recorded_once(client, world):
    """One question in the conversation, one answer, no error row — whatever was resent."""
    world(["not-ready", "not-ready", "ok"])
    agent_id = _agent()
    sid = "w" * 36
    res = _send(client, "/api/chat/{id}", agent_id, session_id=sid)
    assert _answer(res, "/api/chat/{id}") == "ok"
    history = client.get(f"/api/chat/{agent_id}/history", params={"session_id": sid}).json()
    assert [(m["role"], m["text"]) for m in history["messages"]] == [
        ("user", "hi"), ("agent", "ok")]


# ── the time is bounded, and the sender is told in the platform's words ─────────────────


@pytest.mark.parametrize("route", ENTRANCES)
def test_an_environment_that_does_not_come_ends_in_the_platforms_sentence(
    client, world, route
):
    plane, clock = world(["not-ready"], attempt_s=5.0)  # refused for ever
    res = _send(client, route, _agent())
    told = _told(res, route)
    if route.endswith("/invoke"):
        assert res.status_code == 503, res.text
    _clean(res.text)
    assert {k: told[k] for k in STARTING} == STARTING
    assert told["detail"] == {"transient": True, "sent_again": len(plane.calls) - 1}
    # 1 s after the first refusal, then every 2 s after a refusal, and none begun later than
    # the window after the FIRST refusal
    first_refusal = clock.started[0] + clock.attempt_s
    assert clock.sleeps[0] == rt.NOT_READY_FIRST_PAUSE_S
    assert set(clock.sleeps[1:]) == {rt.NOT_READY_BETWEEN_S}
    assert all(at - first_refusal <= rt.NOT_READY_WINDOW_S for at in clock.started[1:])
    # at 5 s a refusal: +1, +8, +15, +22, +29 — five further attempts, the sixth would be late
    assert len(plane.calls) == 6
    # and the wait never outlasts the window by more than one attempt
    assert clock.now - first_refusal <= rt.NOT_READY_WINDOW_S + clock.attempt_s


def test_the_failure_is_what_the_conversation_and_a_reattach_show(client, world):
    world(["not-ready"], attempt_s=5.0)
    agent_id = _agent()
    sid = "x" * 36
    res = _send(client, "/api/chat/{id}", agent_id, session_id=sid)
    told = _told(res, "/api/chat/{id}")
    history = client.get(f"/api/chat/{agent_id}/history", params={"session_id": sid})
    _clean(history.text)
    assert [m["text"] for m in history.json()["messages"] if m["role"] == "error"] == [
        STARTING["message"]]
    replay = client.get(f"/api/chat/{agent_id}/sessions/{sid}/turns/1/stream",
                        params={"from": 0})
    _clean(replay.text)
    assert [data for name, data in _events(replay.text) if name == "error"] == [told]


# ── what is never sent again ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("route", ENTRANCES)
def test_a_turn_that_has_begun_to_answer_is_never_sent_again(client, world, route):
    """An answer that began — a delta arrived — and then failed with the very same words:
    the turn ran, so it is not repeated, and the words still do not reach the sender."""
    plane, clock = world(["begins-then-fails", "ok"])
    res = _send(client, route, _agent())
    told = _told(res, route)
    assert told["code"] == "agent.runtime_error", told
    assert len(plane.calls) == 1 and clock.sleeps == []
    # (the frame's class name is a token the sender may read; its sentence is not)
    assert told["detail"] == {"transient": True, "error_type": "RuntimeClientError"}
    assert "Received error" not in res.text and "CloudWatch" not in res.text


@pytest.mark.parametrize("step", ["runtime-500", "health", "throttle"])
def test_only_the_runtime_that_did_not_answer_is_waited_for(client, world, step):
    """`RuntimeClientError` is also what AgentCore says when the agent's code answered 500
    (the turn ran) or never became healthy; a throttle is another error altogether. None of
    them is "the environment is being replaced", and none is sent again."""
    plane, clock = world([step, "ok"])
    res = _send(client, "/api/chat/{id}", _agent())
    told = _told(res, "/api/chat/{id}")
    assert told["code"] != "agent.runtime_starting", told
    assert len(plane.calls) == 1 and clock.sleeps == []


def test_another_failure_of_a_further_attempt_is_that_failure(client, world):
    """Only the one refusal is waited out. A further attempt that fails in another way ends
    the wait, and the sender is told about that failure."""
    plane, clock = world(["not-ready", "throttle", "ok"])
    res = _send(client, "/api/chat/{id}", _agent())
    told = _told(res, "/api/chat/{id}")
    assert told["code"] == "aws.throttled", told
    assert len(plane.calls) == 2 and clock.sleeps == [rt.NOT_READY_FIRST_PAUSE_S]


@pytest.mark.parametrize("route", ENTRANCES)
@pytest.mark.parametrize("kind", ["byoc", "a2a"])
def test_a_runtime_whose_code_is_not_the_platforms_is_not_sent_again_but_told_the_same(
    client, world, route, kind
):
    """A member's own code (BYOC) may have run part of the turn before its container went
    away, and an A2A runtime answers only when the turn is over: the refusal does not prove
    that nothing ran, so the invocation goes out once. The sender still reads the sentence."""
    plane, clock = world(["not-ready", "a2a-ok" if kind == "a2a" else "ok"])
    agent_id = _agent("byoc") if kind == "byoc" else _agent("zip_runtime", a2a=True)
    res = _send(client, route, agent_id)
    told = _told(res, route)
    if route.endswith("/invoke"):
        assert res.status_code == 503, res.text
    _clean(res.text)
    assert {k: told[k] for k in STARTING} == STARTING
    assert told["detail"] == {"transient": True, "sent_again": 0}
    assert len(plane.calls) == 1 and clock.sleeps == []


def _entrypoints(source: str) -> list[str]:
    """The text of every `@app.entrypoint` function in a template: from its `def` to the
    next definition at column 0."""
    found = []
    for match in re.finditer(r"@app\.entrypoint\nasync def invoke\(", source):
        rest = source[match.end():]
        stop = re.search(r"\n(?=def |async def |class |@|if __name__)", rest)
        found.append(rest[: stop.start() if stop else None])
    return found


def test_the_methods_that_wait_are_the_ones_whose_entrypoint_cannot_have_started():
    """Why sending again cannot run a turn twice. The refusal is AgentCore not getting a
    response from the container. Every entrypoint the platform's templates write is an async
    generator: the SDK answers the invocation's 200 before the generator's first step, so a
    turn that had started would have been a 200 with a stream, never this refusal. The claim
    is checked against the templates the two methods are built from; a member's own code
    (BYOC) and an A2A server (answers when the turn is over) are not in the set."""
    assert invoke_service.WAITS_FOR_ITS_RUNTIME == frozenset({"harness", "zip_runtime"})
    app_dir = Path(invoke_service.__file__).resolve().parents[1]
    templates = [
        path for path in sorted((app_dir / "templates").rglob("*"))
        if path.suffix in (".tmpl", ".hbs") and "@app.entrypoint" in path.read_text()
    ]
    assert {path.name for path in templates} == {"main.py.tmpl", "strands_base_main.py.hbs"}
    assert len(templates) == 3, templates  # the Harness (and its upstream base), the zip runtime
    for path in templates:
        functions = _entrypoints(path.read_text())
        assert functions, path
        for function in functions:
            assert re.search(r"^\s+yield\b", function, re.M), (path, function[:200])
    # the DeepSeek loop replaces the Harness entrypoint with a wrapper that is one as well
    dsh = (app_dir / "deployer" / "harness_dsh.py").read_text()
    wrapper = dsh[dsh.rindex('"\\n@app.entrypoint\\nasync def invoke(payload, context):\\n"'):]
    assert "yield event" in wrapper[:400], wrapper[:400]


# ── the record ──────────────────────────────────────────────────────────────────────────


def _lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "launchpad.turn"]


def test_sending_again_and_the_answer_leave_one_line_each(client, world, caplog):
    world(["not-ready", "not-ready", "ok"], attempt_s=5.0)
    with caplog.at_level(logging.INFO, logger="launchpad.turn"):
        res = _send(client, "/api/chat/{id}", _agent(), session_id="y" * 36)
    assert _answer(res, "/api/chat/{id}") == "ok"
    lines = _lines(caplog)
    (refused,) = [ln for ln in lines if ln.startswith("agentcore_runtime_not_ready ")]
    assert "sent_again=true" in refused and "runtime=x" in refused
    (recovered,) = [ln for ln in lines if ln.startswith("agentcore_runtime_not_ready_recovered ")]
    assert "agentcore_resends=2" in recovered and "total_ms=18000" in recovered
    # what AWS said is in the operator's log, once, and nowhere else
    assert AWS_SENTENCE in refused and AWS_SENTENCE not in recovered


def test_giving_up_leaves_one_line(client, world, caplog):
    world(["not-ready"], attempt_s=5.0)
    with caplog.at_level(logging.INFO, logger="launchpad.turn"):
        _send(client, "/api/chat/{id}", _agent())
    (failed,) = [ln for ln in _lines(caplog)
                 if ln.startswith("agentcore_runtime_not_ready_failed ")]
    assert "agentcore_resends=5" in failed and "waited_ms=" in failed


def test_the_one_sentence_whoever_raises_it():
    """`turn_failure` knows the refusal too: a sender whose path did not go through the
    waiting wrapper (a method added later) reads the same sentence, never the AWS one."""
    told = turn_failure(_refusal(), agent_id="a", session_id="s")
    assert (told.status_code, told.code, told.message) == (
        503, STARTING["code"], STARTING["message"])
    assert told.detail == {"transient": True, "sent_again": 0}
    other = turn_failure(_refusal("Received error (500) from runtime."), agent_id="a")
    assert other.code == "agent.turn_failed"
    # the same words under another status are not AgentCore's 424
    assert not rt.is_runtime_not_ready(_refusal(status=500))
    assert rt.is_runtime_not_ready(_refusal())
    assert not rt.is_runtime_not_ready(RuntimeError(AWS_SENTENCE))
