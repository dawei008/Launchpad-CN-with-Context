"""An answer of a runtime that ends before its first byte: never passed on as it is.

AgentCore ends a session's environment about 912 s after the session's last activity and still gives it the
requests that arrive from about 907 s on (measured). One it has not
answered by then gets 200, ``text/event-stream`` and nothing else. The entry sends a request that only reads
again until the session's new environment answers, and writes an error into the stream for any other.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from pathlib import Path
from urllib.parse import unquote

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from coa_entry import agentcore as module
from coa_entry.agentcore import (
    INTERRUPTED_MESSAGE,
    REPLAYED_MCP_TOOLS,
    REPLAYED_SERVE_ACTIONS,
    STARTING_MESSAGE,
    interrupted_farewell,
    sent_again_after_a_cut,
    starting_farewell,
)
from coa_entry.config import ConfigError, load_config

from .conftest import PUBLIC_ORIGIN, World, WorldFactory
from .fakes import ACCOUNT, MCP_ARN, REGION, SERVE_ARN, SigningKey, make_mcp_token, make_token
from .test_agentcore import SESSION, _sse_events, bearer

SERVE = "/agentcore/serve/"
MCP = "/agentcore/mcp/"


@pytest.fixture
def quick(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The real waits shortened a hundredfold (10 and 20 ms); returns them as they happen."""
    monkeypatch.setattr(module, "_CUT_RESEND_PAUSE_SECONDS", 0.010)
    monkeypatch.setattr(module, "_CUT_RESEND_BETWEEN_SECONDS", 0.020)
    waits: list[float] = []
    real_sleep = asyncio.sleep

    async def recording_sleep(delay: float, *args: object) -> None:
        if delay in (0.010, 0.020):
            waits.append(delay)
        await real_sleep(delay, *args)

    monkeypatch.setattr(module.asyncio, "sleep", recording_sleep)
    return waits


def _tool_call(steps: list[str], *, tool: str = "query", identifier: int | str = 7, **extra: object) -> dict:
    """A tool call of an MCP client whose answers, call by call, are ``steps`` (see the fake's "script")."""
    return {
        "jsonrpc": "2.0",
        "id": identifier,
        "method": "tools/call",
        "params": {"name": tool, "arguments": {"query": "revenue by region"}},
        "mode": "script",
        "steps": steps,
        "nonce": time.time_ns(),
        **extra,
    }


def _serve(steps: list[str], **body: object) -> dict:
    return {"mode": "script", "steps": steps, "nonce": time.time_ns(), **body}


def _logged(caplog: pytest.LogCaptureFixture, message: str) -> list[dict]:
    return [record.fields for record in caplog.records if record.getMessage() == message]


async def _events(response: aiohttp.ClientResponse) -> list[tuple[str | None, dict]]:
    text = (await asyncio.wait_for(response.read(), timeout=10)).decode()
    return [(name, json.loads(data)) for name, data in _sse_events(text)]


# ── A request that only reads is answered after all ────────────────────────────────────────────────────────


@pytest.mark.parametrize("how", ["empty", "breaks"])
async def test_a_tool_call_whose_answer_ended_before_its_first_byte_is_answered_by_a_second_attempt(
    world: World, signing_key: SigningKey, quick: list[float], caplog: pytest.LogCaptureFixture, how: str
) -> None:
    """The MCP runtime's environment was ended under the call - with it whatever in it was about to send its
    own call again. Only the entry is left to notice, and the client still gets the answer."""
    caplog.set_level("INFO", logger="coa_entry")
    token = make_mcp_token(signing_key)
    call = _tool_call([how, "echo"])
    response = await world.client.post(MCP, json=call, headers={**bearer(token), "Mcp-Session-Id": SESSION})
    assert response.status == 200
    ((_, event),) = await _events(response)
    assert json.loads(event["payload"]) == call and event["forwardedToken"] == token

    calls = world.agentcore.requests
    assert len(calls) == 2
    # The same invocation: runtime, body, the user's token header and the session; each attempt signed.
    assert len({c.raw_path for c in calls}) == 1 and MCP_ARN in unquote(calls[0].raw_path)
    assert {c.body for c in calls} == {json.dumps(call).encode()}
    assert {c.header("mcp-session-id") for c in calls} == {SESSION}
    assert all(c.header("authorization").startswith("AWS4-HMAC-SHA256 ") for c in calls)
    assert quick == [0.010]

    (cut,) = _logged(caplog, "agentcore_answer_cut")
    assert cut == {"request_id": cut["request_id"], "runtime": "mcp", "sent_again": True}
    (recovered,) = _logged(caplog, "agentcore_answer_cut_recovered")
    assert (recovered["runtime"], recovered["attempts"]) == ("mcp", 1)
    (access,) = _logged(caplog, "request")
    assert (access["status"], access["upstream_ended"], access["agentcore_resends"], access["resend_status"]) == (
        200,
        "before the first byte",
        1,
        200,
    )
    assert access["bytes_sent"] > 0 and "stream_ended_by" not in access
    # Nothing of the question, the token or the session in what was logged about it.
    logged = json.dumps([cut, recovered])
    assert "revenue" not in logged and token not in logged and SESSION not in logged
    assert world.agentcore_body_budget.held_bytes == 0


async def test_no_environment_yet_is_waited_out_until_the_new_one_answers(
    world: World, signing_key: SigningKey, quick: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    """What a call can meet in the 16 to 19 s between one environment's end and the next one's first answer:
    424 "Received error (502) from runtime", the empty answer again, and (as documented) the
    retryable conflict. None of them is the answer."""
    caplog.set_level("INFO", logger="coa_entry")
    call = _tool_call(["empty", "no-runtime", "empty", "conflict", "no-runtime", "echo"])
    response = await world.client.post(MCP, json=call, headers=bearer(make_mcp_token(signing_key)))
    assert response.status == 200
    ((_, event),) = await _events(response)
    assert json.loads(event["payload"]) == call
    assert len(world.agentcore.requests) == 6
    assert quick == [0.010, 0.020, 0.020, 0.020, 0.020]
    (access,) = _logged(caplog, "request")
    assert (access["agentcore_resends"], access["resend_status"]) == (5, 200)
    # The refusals are not failures of the call, and nothing AgentCore said in them is in the entry's log.
    assert not _logged(caplog, "agentcore_call_failed")
    assert "Received error" not in "".join(record.getMessage() + json.dumps(record.fields) for record in caplog.records)


async def test_a_new_environment_that_takes_its_time_to_start_is_waited_for(
    make_world: WorldFactory, signing_key: SigningKey, quick: list[float]
) -> None:
    """AgentCore holds the call while the new environment starts (8 to 16 s were measured) and the runtime
    then takes its time to answer. Neither is the connect timeout's business, nor the resend time's: once an
    attempt is under way only the silence limit applies."""
    world = await make_world(
        env={
            "ENTRY_AGENTCORE_CONNECT_TIMEOUT_SECONDS": "0.2",
            "ENTRY_AGENTCORE_CUT_RESEND_SECONDS": "0.3",
            "ENTRY_AGENTCORE_IDLE_TIMEOUT_SECONDS": "5",
        }
    )
    call = _tool_call(["empty", "echo"], starts_after_seconds=1.0)
    started = time.monotonic()
    response = await world.client.post(MCP, json=call, headers=bearer(make_mcp_token(signing_key)))
    ((_, event),) = await _events(response)
    assert json.loads(event["payload"]) == call
    assert time.monotonic() - started >= 1.0 and len(world.agentcore.requests) == 2


@pytest.mark.parametrize(
    "body",
    [
        {"action": "getRecentSession", "namespace": "ns"},
        {"action": "getSessionHistory", "sessionId": "s-1"},
        {"action": "listSessions"},
        {"action": "listQueryTraces", "namespace": "ns"},
        {"action": "getQueryTrace", "namespace": "ns", "requestId": "r"},
        {"action": "translate", "query": "q", "namespace": "ns"},
        {"action": "kbSearch", "query": "q", "namespace": "ns"},
        {"action": "graphTraverse", "namespace": "ns"},
        {"query": "revenue", "namespace": "ns"},  # a question that is not a stream
    ],
    ids=lambda body: body.get("action", "question"),
)
async def test_what_the_console_asks_the_question_service_without_writing_is_sent_again(
    world: World, signing_key: SigningKey, quick: list[float], body: dict
) -> None:
    question = _serve(["empty", "echo"], **body)
    response = await world.client.post(
        SERVE,
        json=question,
        headers={**bearer(make_token(signing_key)), "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": SESSION},
    )
    assert response.status == 200
    ((_, event),) = await _events(response)
    assert json.loads(event["payload"]) == question and event["session"] == SESSION
    assert len(world.agentcore.requests) == 2 and SERVE_ARN in unquote(world.agentcore.requests[1].raw_path)


# ── A request that may write, or one that cannot be answered in time, ends in an error the client can read ──


@pytest.mark.parametrize(
    ("body", "why"),
    [
        ({"action": "createSession", "namespace": "ns"}, "a second attempt would create a second conversation"),
        ({"action": "deleteSession", "sessionId": "s-1"}, "a write"),
        ({"action": "somethingNew"}, "not known to read only"),
        ({"action": ["getRecentSession"]}, "not an action at all"),
        ({"query": "revenue", "namespace": "ns", "stream": True}, "the Playground's first question"),
        ({"query": "revenue", "namespace": "ns", "stream": True, "sessionId": "s-1"}, "a later one: the user decides"),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
async def test_a_request_that_may_write_is_not_sent_again_and_ends_in_an_error(
    world: World, signing_key: SigningKey, quick: list[float], caplog: pytest.LogCaptureFixture, body: dict, why: str
) -> None:
    caplog.set_level("INFO", logger="coa_entry")
    question = _serve(["empty", "echo"], requestId="req-9", **body)
    response = await world.client.post(SERVE, json=question, headers=bearer(make_token(signing_key)))
    assert response.status == 200
    ((name, error),) = await _events(response)
    assert name is None and len(world.agentcore.requests) == 1 and quick == []
    if body.get("stream"):
        # As the question service itself reports an error in a stream; the type is the one the Playground
        # shows as "interrupted, ask again" with its Retry button.
        assert error == {
            "type": "error",
            "requestId": "req-9",
            "timestamp": error["timestamp"],
            "payload": {"error": "StreamEnded", "message": INTERRUPTED_MESSAGE, "statusCode": 503},
        }
    else:
        assert error == {
            "error": "StreamEnded",
            "message": INTERRUPTED_MESSAGE,
            "requestId": "req-9",
            "statusCode": 503,
        }
    (cut,) = _logged(caplog, "agentcore_answer_cut")
    assert (cut["runtime"], cut["sent_again"]) == ("serve", False)
    (access,) = _logged(caplog, "request")
    assert access["stream_ended_by"] == "interrupted answer" and "agentcore_resends" not in access


@pytest.mark.parametrize(
    "call",
    [
        _tool_call(["empty", "echo"], tool="write_something"),
        {"jsonrpc": "2.0", "id": "a-1", "method": "resources/subscribe", "mode": "script", "steps": ["empty", "echo"]},
    ],
    ids=["a tool the entry does not know", "another method"],
)
async def test_an_mcp_request_not_known_to_read_only_ends_in_a_json_rpc_error(
    world: World, signing_key: SigningKey, quick: list[float], call: dict
) -> None:
    response = await world.client.post(MCP, json=call, headers=bearer(make_mcp_token(signing_key)))
    assert response.status == 200
    ((name, error),) = await _events(response)
    assert name == "message"
    assert error == {"jsonrpc": "2.0", "id": call["id"], "error": {"code": -32000, "message": INTERRUPTED_MESSAGE}}
    assert len(world.agentcore.requests) == 1


async def test_the_attempts_stop_when_their_time_is_up_and_the_client_is_told(
    make_world: WorldFactory, signing_key: SigningKey, quick: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="coa_entry")
    world = await make_world(env={"ENTRY_AGENTCORE_CUT_RESEND_SECONDS": "0.075"})
    call = _tool_call(["empty", "no-runtime"])  # and 424 for ever after
    response = await world.client.post(MCP, json=call, headers=bearer(make_mcp_token(signing_key)))
    ((_, error),) = await _events(response)
    assert error["error"] == {"code": -32000, "message": INTERRUPTED_MESSAGE} and error["id"] == 7
    # 10 ms, then every 20 ms while the next attempt would still start within 75 ms of the cut.
    assert quick[0] == 0.010 and 2 <= len(quick) <= 4
    assert len(world.agentcore.requests) == 1 + len(quick)
    assert not _logged(caplog, "agentcore_answer_cut_recovered")
    assert ACCOUNT not in json.dumps(error) and "runtime" not in error["error"]["message"]


@pytest.mark.parametrize("then", ["leaky-500", "throttle", "aws-error", "json", "plain-conflict", "redirect"])
async def test_a_further_attempt_that_fails_in_any_other_way_ends_the_attempts(
    world: World, signing_key: SigningKey, quick: list[float], caplog: pytest.LogCaptureFixture, then: str
) -> None:
    """Only "no environment yet" is waited out. Any other answer of a further attempt is not passed on (the
    client is reading an event stream that has begun) and not tried again; nothing AWS said reaches the client."""
    caplog.set_level("INFO", logger="coa_entry")
    call = _tool_call(["empty", then, "echo"])
    response = await world.client.post(MCP, json=call, headers=bearer(make_mcp_token(signing_key)))
    assert response.status == 200
    text = (await asyncio.wait_for(response.read(), timeout=10)).decode()
    ((_, data),) = _sse_events(text)
    assert json.loads(data)["error"]["message"] == INTERRUPTED_MESSAGE
    assert len(world.agentcore.requests) == 2 and quick == [0.010]
    assert ACCOUNT not in text and "arn:" not in text and "elsewhere.example" not in text
    assert len(_logged(caplog, "agentcore_call_failed")) == 1


async def test_a_runtime_that_cannot_be_reached_for_the_further_attempt_ends_in_the_error(
    make_world: WorldFactory, signing_key: SigningKey, quick: list[float]
) -> None:
    world = await make_world()
    call = _tool_call(["empty", "echo"])

    async def platform(request: web.Request, body: bytes) -> web.StreamResponse | None:
        if len(world.agentcore.requests) == 1:
            return None  # the first attempt: the script's "empty"
        assert request.transport is not None
        request.transport.close()  # the second: no answer at all
        return web.Response()

    world.agentcore.platform = platform
    response = await world.client.post(MCP, json=call, headers=bearer(make_mcp_token(signing_key)))
    ((_, error),) = await _events(response)
    assert error["error"]["message"] == INTERRUPTED_MESSAGE and len(world.agentcore.requests) == 2


async def test_with_the_time_set_to_zero_nothing_is_sent_again(
    make_world: WorldFactory, signing_key: SigningKey, quick: list[float]
) -> None:
    world = await make_world(env={"ENTRY_AGENTCORE_CUT_RESEND_SECONDS": "0"})
    response = await world.client.post(
        MCP, json=_tool_call(["empty", "echo"]), headers=bearer(make_mcp_token(signing_key))
    )
    ((_, error),) = await _events(response)
    assert error["error"]["message"] == INTERRUPTED_MESSAGE
    assert len(world.agentcore.requests) == 1 and quick == []


@pytest.mark.parametrize("bad", ["-1", "121", "nan", "soon"])
def test_the_resend_time_is_bounded(bad: str) -> None:
    base = {"ENTRY_PUBLIC_ORIGIN": PUBLIC_ORIGIN, "AWS_REGION": REGION, "ENTRY_ALLOW_PLAINTEXT": "true"}
    assert load_config(base).agentcore_cut_resend_seconds == 30
    with pytest.raises(ConfigError, match="ENTRY_AGENTCORE_CUT_RESEND_SECONDS"):
        load_config({**base, "ENTRY_AGENTCORE_CUT_RESEND_SECONDS": bad})


@pytest.mark.parametrize(
    "body",
    [
        {"jsonrpc": "2.0", "method": "notifications/initialized", "mode": "script", "steps": ["empty"]},
        [{"jsonrpc": "2.0", "id": 1, "method": "ping"}],
    ],
    ids=["a notification", "a batch"],
)
async def test_an_empty_event_stream_with_no_request_to_answer_is_cut_not_ended_as_if_complete(
    world: World, signing_key: SigningKey, quick: list[float], body: object
) -> None:
    async def platform(request: web.Request, _body: bytes) -> web.StreamResponse | None:
        if isinstance(body, dict):
            return None
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        await response.write_eof()
        return response

    world.agentcore.platform = platform
    response = await world.client.post(MCP, json=body, headers=bearer(make_mcp_token(signing_key)))
    assert response.status == 200
    with pytest.raises(aiohttp.ClientPayloadError):
        await asyncio.wait_for(response.read(), timeout=10)
    assert len(world.agentcore.requests) == 1


# ── What is not this case is not sent again ──────────────────────────────────────────────────────────────


async def test_an_answer_that_is_not_an_event_stream_may_be_empty(
    world: World, signing_key: SigningKey, quick: list[float]
) -> None:
    """A notification is answered 202 without a body: that is its whole answer."""
    notification = {"jsonrpc": "2.0", "method": "notifications/initialized", "mode": "accepted"}
    response = await world.client.post(MCP, json=notification, headers=bearer(make_mcp_token(signing_key)))
    assert response.status == 202 and await response.read() == b""
    assert len(world.agentcore.requests) == 1 and quick == []


@pytest.mark.parametrize("then", ["cut", "silent"])
async def test_a_second_answer_that_has_begun_is_never_repeated_either(
    make_world: WorldFactory, signing_key: SigningKey, quick: list[float], then: str
) -> None:
    world = await make_world(env={"ENTRY_AGENTCORE_IDLE_TIMEOUT_SECONDS": "1"})
    call = _tool_call(["empty", then, "echo"])
    response = await world.client.post(MCP, json=call, headers=bearer(make_mcp_token(signing_key)))
    assert response.status == 200
    if then == "cut":
        with pytest.raises(aiohttp.ClientPayloadError):
            await response.read()
    else:
        text = (await asyncio.wait_for(response.read(), timeout=10)).decode()
        assert "forwardedToken" in text and "seconds of silence" in text and INTERRUPTED_MESSAGE not in text
    assert len(world.agentcore.requests) == 2


async def _begins_and_says_nothing(request: web.Request, _body: bytes) -> web.StreamResponse:
    """200, an event stream, and then silence: what a runtime that is still working on its one event, or is
    stuck, looks like. The headers of an invocation come at once; its first byte only with the answer."""
    response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
    await response.prepare(request)
    await asyncio.sleep(3600)
    return response


async def test_an_answer_that_is_silent_from_its_start_is_not_taken_for_one_that_ended(
    make_world: WorldFactory, signing_key: SigningKey, quick: list[float]
) -> None:
    """Silence is not an end. The read that times out raises an error that is a connection error as well
    (aiohttp's), and it must not be read as "broke off before its first byte": the request would be sent a
    second time, and its client would wait a second idle time, for an answer that is merely slow or stuck."""
    world = await make_world(env={"ENTRY_AGENTCORE_IDLE_TIMEOUT_SECONDS": "1"})
    world.agentcore.platform = _begins_and_says_nothing
    call = _tool_call(["echo"])
    response = await world.client.post(MCP, json=call, headers=bearer(make_mcp_token(signing_key)))
    assert response.status == 200
    ((name, error),) = await _events(response)
    assert name == "message" and error["id"] == call["id"]
    assert "seconds of silence" in error["error"]["message"] and INTERRUPTED_MESSAGE not in error["error"]["message"]
    assert len(world.agentcore.requests) == 1 and quick == []


async def test_a_further_attempt_that_is_silent_from_its_start_ends_the_attempts(
    make_world: WorldFactory, signing_key: SigningKey, quick: list[float]
) -> None:
    """The same for an attempt after a cut: one that begins and then says nothing is not "no environment
    yet". It is not followed by another; the client is told that the answer was interrupted."""
    world = await make_world(env={"ENTRY_AGENTCORE_IDLE_TIMEOUT_SECONDS": "1"})
    seen = 0

    async def platform(request: web.Request, body: bytes) -> web.StreamResponse | None:
        nonlocal seen
        seen += 1
        return None if seen == 1 else await _begins_and_says_nothing(request, body)

    world.agentcore.platform = platform
    call = _tool_call(["empty"])
    response = await world.client.post(MCP, json=call, headers=bearer(make_mcp_token(signing_key)))
    assert response.status == 200
    ((_, error),) = await _events(response)
    assert error == {"jsonrpc": "2.0", "id": call["id"], "error": {"code": -32000, "message": INTERRUPTED_MESSAGE}}
    assert len(world.agentcore.requests) == 2 and quick == [0.010]


async def test_a_client_that_leaves_during_the_wait_ends_the_attempts(
    make_world: WorldFactory, signing_key: SigningKey, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(module, "_CUT_RESEND_PAUSE_SECONDS", 1.0)
    world = await make_world(guarded=True)
    body = json.dumps(_tool_call(["empty", "echo"])).encode()
    _, writer = await asyncio.open_connection("127.0.0.1", world.port)
    writer.write(
        f"POST {MCP} HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {make_mcp_token(signing_key)}\r\n"
        f"Content-Length: {len(body)}\r\n\r\n".encode()
        + body
    )
    await writer.drain()
    await asyncio.sleep(0.4)  # the empty answer has come; the entry is waiting to send again
    assert len(world.agentcore.requests) == 1
    writer.transport.abort()
    await asyncio.sleep(1.6)  # well past the wait
    assert len(world.agentcore.requests) == 1
    assert world.agentcore_body_budget.held_bytes == 0


async def test_only_a_caller_whose_token_has_been_verified_gets_anything_sent_again(
    world: World, quick: list[float]
) -> None:
    response = await world.client.post(MCP, json=_tool_call(["empty", "echo"]), headers=bearer("not-a-token"))
    assert response.status == 401 and world.agentcore.requests == [] and quick == []


# ── The sender that would have sent again is itself ended: the whole chain ────────────────────────────────


async def test_the_mcp_runtime_is_ended_while_it_waits_to_send_again_and_the_entry_gets_the_answer(
    world: World, signing_key: SigningKey, quick: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both environments are ended together, with the MCP runtime's real client in the middle.

    A person's MCP session and the question-service session it uses went idle together, so AgentCore ends the
    two environments together. The question service's goes first, under the call: the MCP runtime's client
    notices the cut and begins its one-second wait before sending again. Then the MCP runtime's own
    environment is ended (0.4 s later) and the entry is handed an answer without a byte. The entry
    sends the tool call again; the new MCP environment asks the new question-service environment; the
    client gets the answer.
    """
    context_manager = pytest.importorskip("coa_mcp.clients.context_manager")
    structlog = pytest.importorskip("structlog")
    monkeypatch.setenv("AGENTCORE_INBOUND_AUTH", "jwt")

    # The question service behind AgentCore: its first environment is ended under the call it is given.
    asked: list[dict] = []
    question_service_ended = asyncio.Event()

    async def question_service(request: web.Request) -> web.StreamResponse:
        asked.append(await request.json())
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        if len(asked) == 1:
            await asyncio.sleep(0.05)
            await response.write_eof()
            question_service_ended.set()
            return response
        await response.write(b'data: {"result": {"rows": 1}, "requestId": "r-1"}\n\n')
        await response.write_eof()
        return response

    app = web.Application()
    app.router.add_post("/invocations", question_service)
    behind = TestServer(app)
    await behind.start_server()

    # The MCP runtime as AgentCore runs it: an environment per session, until AgentCore ends it.
    environments: list[str] = []
    clients = []

    async def mcp_runtime(request: web.Request, body: bytes) -> web.StreamResponse | None:
        if MCP_ARN not in unquote(request.raw_path):
            return None
        call = json.loads(body)
        client = context_manager.ContextManagerClient(runtime_arn=SERVE_ARN, region=REGION)
        client._url = str(behind.make_url("/invocations"))
        clients.append(client)
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        tool = asyncio.create_task(
            client.invoke(
                {"query": call["params"]["arguments"]["query"], "namespace": "ns", "options": {"timeoutMs": 30000}},
                "the-users-token",
                runtime_session_id="coa-mcp-" + "0" * 64,
            )
        )
        if not environments:
            environments.append("ended while its client waited to send again")
            await question_service_ended.wait()
            await asyncio.sleep(0.1)  # the client has seen the cut and is in its pause; then this environment goes
            assert not tool.done()
            tool.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await tool
            await response.write_eof()  # what AgentCore hands the entry: 200, an event stream, nothing in it
            return response
        environments.append("answered")
        answer = {"jsonrpc": "2.0", "id": call["id"], "result": {"content": [{"type": "text", "text": await tool}]}}
        await response.write(b"event: message\ndata: " + json.dumps(answer, default=str).encode() + b"\n\n")
        await response.write_eof()
        return response

    world.agentcore.platform = mcp_runtime
    call = {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {"name": "query", "arguments": {"query": "total of the paid orders"}},
    }
    try:
        with structlog.testing.capture_logs() as mcp_logs:
            response = await world.client.post(MCP, json=call, headers=bearer(make_mcp_token(signing_key)))
            assert response.status == 200
            ((name, message),) = await _events(response)
    finally:
        for client in clients:
            await client.close()
        await behind.close()

    assert (name, message["id"]) == ("message", 3)
    assert message["result"]["content"][0]["text"] == {"result": {"rows": 1}, "requestId": "r-1"}
    assert environments == ["ended while its client waited to send again", "answered"]
    # The MCP runtime's client did decide to send again - and never got to: its one further call to the question
    # service was never made. The second call there came from the new MCP environment.
    cuts = [entry for entry in mcp_logs if entry["event"] == "cm_invoke_stream_cut"]
    assert [entry["retry"] for entry in cuts] == [True]
    assert not [entry for entry in mcp_logs if entry["event"] == "cm_invoke_stream_cut_recovered"]
    assert len(asked) == 2 and len(world.agentcore.requests) == 2
    assert quick == [0.010]


# ── Which requests, and what is written ─────────────────────────────────────────────────────────────────


def test_which_requests_are_sent_again() -> None:
    def again(body: object, *, mcp: bool) -> bool:
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        return sent_again_after_a_cut(mcp=mcp, request_body=raw)

    for tool in REPLAYED_MCP_TOOLS:
        assert again({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool}}, mcp=True)
    for method in ("initialize", "ping", "tools/list"):
        assert again({"jsonrpc": "2.0", "id": 1, "method": method}, mcp=True)
    for body in (
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "delete_everything"}},
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call"},
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": ["query"]},
        {"jsonrpc": "2.0", "id": 1, "method": "resources/subscribe"},
        {"jsonrpc": "2.0", "id": 1},
        [{"jsonrpc": "2.0", "id": 1, "method": "ping"}],
        b"",
        b"\xff\xfe not json",
        "query",
    ):
        assert not again(body, mcp=True)
    # The question service's actions are not the MCP runtime's methods, and the other way round.
    assert not again({"action": "getRecentSession"}, mcp=True)
    assert again({"method": "tools/call", "query": "q"}, mcp=False)  # no action, not a stream: a question
    for action in REPLAYED_SERVE_ACTIONS:
        assert again({"action": action}, mcp=False)
        assert again({"action": action, "stream": True}, mcp=False)  # an action is never a stream
    for body in ({"action": "createSession"}, {"action": "deleteSession"}, {"action": ""}, {"action": 1}, [], b""):
        assert not again(body, mcp=False)
    assert again({"query": "q"}, mcp=False) and again({"query": "q", "stream": False}, mcp=False)
    # A question asked as a stream is the user's to ask again, with or without a conversation named.
    for stream in (True, 1, "yes"):
        assert not again({"query": "q", "stream": stream}, mcp=False)
        assert not again({"query": "q", "stream": stream, "sessionId": "01J"}, mcp=False)


def test_what_is_written_into_an_interrupted_answer() -> None:
    def written(body: object, *, mcp: bool) -> object:
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        farewell = interrupted_farewell(mcp=mcp, request_body=raw)
        if farewell is None:
            return None
        ((name, data),) = _sse_events(farewell.decode())
        assert farewell.endswith(b"\n\n")
        return name, json.loads(data)

    for identifier in (7, "call-7", 0):
        assert written({"jsonrpc": "2.0", "id": identifier, "method": "tools/call"}, mcp=True) == (
            "message",
            {"jsonrpc": "2.0", "id": identifier, "error": {"code": -32000, "message": INTERRUPTED_MESSAGE}},
        )
    for body in ({"jsonrpc": "2.0", "method": "notifications/x"}, {"id": True}, {"id": None}, [{"id": 1}], b""):
        assert written(body, mcp=True) is None
    flat = {"error": "StreamEnded", "message": INTERRUPTED_MESSAGE, "requestId": "", "statusCode": 503}
    assert written({"action": "createSession"}, mcp=False) == (None, flat)
    assert written(b"not json", mcp=False) == (None, flat)
    assert written({"action": "createSession", "requestId": "r-1"}, mcp=False) == (None, {**flat, "requestId": "r-1"})
    name, event = written({"query": "q", "stream": True, "requestId": 5}, mcp=False)  # type: ignore[misc]
    assert name is None and event["type"] == "error" and event["requestId"] == ""
    assert event["payload"] == {"error": "StreamEnded", "message": INTERRUPTED_MESSAGE, "statusCode": 503}


def test_the_message_is_one_the_console_has_a_translation_for() -> None:
    """The Playground looks the error's type up in its catalogue; the English sentence is the catalogue's key."""
    frontend = Path(__file__).resolve().parents[3] / "launchpad" / "frontend" / "src" / "coa"
    if not frontend.is_dir():
        pytest.skip("the console's sources are not next to this tree")
    assert f'StreamEnded: "{INTERRUPTED_MESSAGE}"' in (frontend / "components/Chat/playground-errors.ts").read_text()
    assert f'"{INTERRUPTED_MESSAGE}":' in (frontend / "i18n/messages.zh-CN.ts").read_text()


def test_the_tools_and_actions_sent_again_are_the_ones_that_exist_and_only_read() -> None:
    """The entry's two lists against the sources they describe: a tool or action that is added there is not
    sent again until someone has looked at it and added it here."""
    packages = Path(__file__).resolve().parents[2] / "packages"
    tools = (packages / "mcp-server/src/coa_mcp/service_tools.py").read_text()
    declared = tools[tools.index("TOOL_NAMES = (") : tools.index(")", tools.index("TOOL_NAMES = ("))]
    assert {name.strip(' "') for name in declared.split("(", 1)[1].split(",") if name.strip()} == REPLAYED_MCP_TOOLS
    serve = (packages / "context-manager/src/coa_serve/main.py").read_text()
    traces = (packages / "context-manager/src/coa_serve/query_trace_actions.py").read_text()
    # The two actions that read a session's messages are named where they are handled.
    sessions = (packages / "context-manager/src/coa_serve/session_actions.py").read_text()
    for action in REPLAYED_SERVE_ACTIONS:
        assert any(f'"{action}"' in source for source in (serve, traces, sessions)), action
    # The two that write are known to the question service and deliberately absent here.
    for action in ("createSession", "deleteSession"):
        assert f'action == "{action}"' in serve and action not in REPLAYED_SERVE_ACTIONS


# ── An attempt after a cut that is refused the way an MCP-protocol runtime is refused ─────────────────────


@pytest.mark.parametrize("refusal", ["mcp-no-runtime", "mcp-conflict", "mcp-tool-error"])
async def test_the_json_rpc_form_of_no_environment_yet_is_waited_out_too(
    world: World, signing_key: SigningKey, quick: list[float], caplog: pytest.LogCaptureFixture, refusal: str
) -> None:
    """For a runtime of the MCP protocol AgentCore says "no environment yet" as HTTP 200 with a JSON-RPC
    error that is not an event stream (-32010 for the 424, -32005 for the retryable conflict). The entry waits
    these out like the 424: read as any other failure they would end a tool call sent in the window in
    "The answer was interrupted"."""
    caplog.set_level("INFO", logger="coa_entry")
    call = _tool_call(["empty", refusal, "no-runtime", refusal, "echo"])
    response = await world.client.post(MCP, json=call, headers=bearer(make_mcp_token(signing_key)))
    assert response.status == 200
    ((_, event),) = await _events(response)
    assert json.loads(event["payload"]) == call
    assert len(world.agentcore.requests) == 5
    assert quick == [0.010, 0.020, 0.020, 0.020]
    (recovered,) = _logged(caplog, "agentcore_answer_cut_recovered")
    assert recovered["attempts"] == 4
    # Not failures of the call, and nothing AgentCore said in them is in the entry's log.
    assert not _logged(caplog, "agentcore_call_failed")
    logged = "".join(record.getMessage() + json.dumps(record.fields) for record in caplog.records)
    assert "Received error" not in logged and "CloudWatch" not in logged


async def test_any_other_json_rpc_error_of_a_further_attempt_still_ends_the_attempts(
    world: World, signing_key: SigningKey, quick: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="coa_entry")
    call = _tool_call(["empty", "mcp-internal", "echo"])
    response = await world.client.post(MCP, json=call, headers=bearer(make_mcp_token(signing_key)))
    text = (await asyncio.wait_for(response.read(), timeout=10)).decode()
    ((_, data),) = _sse_events(text)
    assert json.loads(data)["error"]["message"] == INTERRUPTED_MESSAGE
    assert len(world.agentcore.requests) == 2 and quick == [0.010]
    assert ACCOUNT not in text
    (failed,) = _logged(caplog, "agentcore_call_failed")
    assert failed["status"] == 200 and "-32603" in failed["detail"]  # what it said is in the log


async def test_the_question_service_is_not_read_as_json_rpc(
    world: World, signing_key: SigningKey, quick: list[float]
) -> None:
    """The JSON-RPC form is the MCP runtime's. On the question service's route a 200 that is not an event
    stream is not looked into."""
    body = _serve(["empty", "mcp-no-runtime", "echo"], action="listSessions")
    response = await world.client.post(SERVE, json=body, headers=bearer(make_token(signing_key)))
    ((_, error),) = await _events(response)
    assert error["message"] == INTERRUPTED_MESSAGE and len(world.agentcore.requests) == 2


# ── The FIRST attempt meets "no environment yet" ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("refusal", ["no-runtime", "mcp-no-runtime"])
async def test_a_tool_call_refused_for_want_of_an_environment_is_sent_again_and_answered(
    world: World, signing_key: SigningKey, quick: list[float], caplog: pytest.LogCaptureFixture, refusal: str
) -> None:
    """A request that arrives just after AgentCore ended the idle environment is not cut: it is refused -
    424 "Received error (502) from runtime", or for the MCP runtime the same as a JSON-RPC error in a 200.
    Nothing has been sent to the client and the request only reads, so it is sent again."""
    caplog.set_level("INFO", logger="coa_entry")
    token = make_mcp_token(signing_key)
    call = _tool_call([refusal, refusal, "echo"])
    response = await world.client.post(MCP, json=call, headers={**bearer(token), "Mcp-Session-Id": SESSION})
    assert response.status == 200
    ((_, event),) = await _events(response)
    assert json.loads(event["payload"]) == call and event["forwardedToken"] == token

    calls = world.agentcore.requests
    assert len(calls) == 3 and quick == [0.010, 0.020]
    assert {c.body for c in calls} == {json.dumps(call).encode()}
    assert {c.header("mcp-session-id") for c in calls} == {SESSION}
    assert all(c.header("authorization").startswith("AWS4-HMAC-SHA256 ") for c in calls)

    (refused,) = _logged(caplog, "agentcore_runtime_not_ready")
    assert refused == {"request_id": refused["request_id"], "runtime": "mcp", "sent_again": True}
    (recovered,) = _logged(caplog, "agentcore_runtime_not_ready_recovered")
    assert (recovered["runtime"], recovered["attempts"]) == ("mcp", 2)
    (access,) = _logged(caplog, "request")
    assert (access["status"], access["agentcore_resends"], access["resend_status"]) == (200, 2, 200)
    assert "stream_ended_by" not in access and not _logged(caplog, "agentcore_call_failed")
    logged = "".join(record.getMessage() + json.dumps(record.fields) for record in caplog.records)
    assert "Received error" not in logged and token not in logged and "revenue" not in logged
    assert world.agentcore_body_budget.held_bytes == 0


@pytest.mark.parametrize(
    "body",
    [
        {"action": "listSessions"},
        {"action": "getQueryTrace", "namespace": "ns", "requestId": "r"},
        {"query": "revenue", "namespace": "ns"},  # a question that is not a stream
    ],
    ids=lambda body: body.get("action", "question"),
)
async def test_what_the_console_only_reads_from_the_question_service_is_sent_again_too(
    world: World, signing_key: SigningKey, quick: list[float], body: dict
) -> None:
    sent = _serve(["no-runtime", "echo"], **body)
    response = await world.client.post(SERVE, json=sent, headers=bearer(make_token(signing_key)))
    assert response.status == 200
    ((_, event),) = await _events(response)
    assert json.loads(event["payload"]) == sent
    assert len(world.agentcore.requests) == 2 and quick == [0.010]


async def test_what_comes_while_the_new_environment_starts_is_waited_out(
    world: World, signing_key: SigningKey, quick: list[float]
) -> None:
    call = _tool_call(["no-runtime", "conflict", "mcp-no-runtime", "empty", "echo"])
    response = await world.client.post(MCP, json=call, headers=bearer(make_mcp_token(signing_key)))
    assert response.status == 200
    ((_, event),) = await _events(response)
    assert json.loads(event["payload"]) == call
    # The answer that began and ended empty is the cut: from there the attempts are the cut's (one more).
    assert len(world.agentcore.requests) == 5


@pytest.mark.parametrize("mcp", [True, False], ids=["mcp", "serve"])
async def test_an_environment_that_does_not_come_ends_in_our_own_sentence(
    make_world: WorldFactory, signing_key: SigningKey, quick: list[float], caplog: pytest.LogCaptureFixture, mcp: bool
) -> None:
    caplog.set_level("INFO", logger="coa_entry")
    world = await make_world(env={"ENTRY_AGENTCORE_CUT_RESEND_SECONDS": "0.075"})
    if mcp:
        response = await world.client.post(
            MCP, json=_tool_call(["no-runtime"]), headers=bearer(make_mcp_token(signing_key))
        )
        ((name, error),) = await _events(response)
        assert name == "message" and error == {
            "jsonrpc": "2.0",
            "id": 7,
            "error": {"code": -32000, "message": STARTING_MESSAGE},
        }
    else:
        sent = _serve(["no-runtime"], action="listSessions", requestId="r-9")
        response = await world.client.post(SERVE, json=sent, headers=bearer(make_token(signing_key)))
        ((_, error),) = await _events(response)
        assert error == {
            "error": "RuntimeStarting",
            "message": STARTING_MESSAGE,
            "requestId": "r-9",
            "statusCode": 503,
        }
    assert response.status == 200
    # 10 ms, then every 20 ms while the next attempt would still start within 75 ms of the first refusal.
    assert quick[0] == 0.010 and 2 <= len(quick) <= 4
    assert len(world.agentcore.requests) == 1 + len(quick)
    (access,) = _logged(caplog, "request")
    assert access["stream_ended_by"] == "runtime not ready" and access["agentcore_resends"] == len(quick)
    assert not _logged(caplog, "agentcore_runtime_not_ready_recovered")
    text = json.dumps(error)
    assert ACCOUNT not in text and "Received error" not in text and "CloudWatch" not in text


@pytest.mark.parametrize(
    ("path", "body", "refusal"),
    [
        (SERVE, {"query": "revenue", "namespace": "ns", "stream": True, "requestId": "r-1"}, "no-runtime"),
        (SERVE, {"action": "createSession", "namespace": "ns"}, "no-runtime"),
        (MCP, {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "new_tool"}}, "no-runtime"),
        (MCP, {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "new_tool"}}, "mcp-no-runtime"),
    ],
    ids=["stream-question", "createSession", "unknown-tool", "unknown-tool-json-rpc"],
)
async def test_a_request_that_may_write_is_sent_once_and_told_in_our_own_sentence(
    world: World,
    signing_key: SigningKey,
    quick: list[float],
    caplog: pytest.LogCaptureFixture,
    path: str,
    body: dict,
    refusal: str,
) -> None:
    """Not sent again: the refusal does not prove to the entry that nothing was done. What changes is what
    the client reads - not a bare 424, nor on the MCP route AgentCore's own JSON-RPC error."""
    caplog.set_level("INFO", logger="coa_entry")
    sent = {**body, "mode": "script", "steps": [refusal, "echo"], "nonce": time.time_ns()}
    token = make_mcp_token(signing_key) if path == MCP else make_token(signing_key)
    response = await world.client.post(path, json=sent, headers=bearer(token))
    assert response.status == 200
    text = (await asyncio.wait_for(response.read(), timeout=10)).decode()
    ((_, data),) = _sse_events(text)
    told = json.loads(data)
    if path == MCP:
        assert told == {"jsonrpc": "2.0", "id": 9, "error": {"code": -32000, "message": STARTING_MESSAGE}}
    elif sent.get("stream"):
        assert told["type"] == "error" and told["requestId"] == "r-1"
        assert told["payload"] == {"error": "RuntimeStarting", "message": STARTING_MESSAGE, "statusCode": 503}
    else:
        assert (told["error"], told["message"]) == ("RuntimeStarting", STARTING_MESSAGE)
    assert len(world.agentcore.requests) == 1 and quick == []
    assert "Received error" not in text and "CloudWatch" not in text and "-32010" not in text
    (refused,) = _logged(caplog, "agentcore_runtime_not_ready")
    assert refused["sent_again"] is False
    (access,) = _logged(caplog, "request")
    assert access["stream_ended_by"] == "runtime not ready" and "agentcore_resends" not in access


async def test_with_the_time_set_to_zero_a_refused_request_is_not_sent_again_either(
    make_world: WorldFactory, signing_key: SigningKey, quick: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="coa_entry")
    world = await make_world(env={"ENTRY_AGENTCORE_CUT_RESEND_SECONDS": "0"})
    response = await world.client.post(
        MCP, json=_tool_call(["no-runtime", "echo"]), headers=bearer(make_mcp_token(signing_key))
    )
    ((_, error),) = await _events(response)
    assert error["error"]["message"] == STARTING_MESSAGE
    assert len(world.agentcore.requests) == 1 and quick == []
    (refused,) = _logged(caplog, "agentcore_runtime_not_ready")
    assert refused["sent_again"] is False  # the line says what was done


async def test_the_conflict_that_is_not_retryable_is_not_waited_for_in_its_json_rpc_form(
    world: World, signing_key: SigningKey, quick: list[float]
) -> None:
    """-32005 is both conflicts; only the message tells them apart. The plain one ends a cut's attempts, and
    as a first answer it is passed on as the answer it is."""
    token = make_mcp_token(signing_key)
    response = await world.client.post(
        MCP, json=_tool_call(["empty", "mcp-plain-conflict", "echo"]), headers=bearer(token)
    )
    ((_, error),) = await _events(response)
    assert error["error"]["message"] == INTERRUPTED_MESSAGE and len(world.agentcore.requests) == 2
    response = await world.client.post(MCP, json=_tool_call(["mcp-plain-conflict", "echo"]), headers=bearer(token))
    assert response.content_type == "application/json" and (await response.json())["error"]["code"] == -32005
    assert len(world.agentcore.requests) == 3 and quick == [0.010]


@pytest.mark.parametrize(
    ("first", "status"),
    [("runtime-500", 424), ("leaky-500", 500), ("throttle", 429), ("aws-error", 502)],
)
async def test_only_the_runtime_that_did_not_answer_is_waited_for(
    world: World, signing_key: SigningKey, quick: list[float], first: str, status: int
) -> None:
    """424 is also what AgentCore answers when the runtime's own code answered 500 - the call ran. That, and
    every other failure of a first attempt, is answered at once with its status and not sent again."""
    response = await world.client.post(
        MCP, json=_tool_call([first, "echo"]), headers=bearer(make_mcp_token(signing_key))
    )
    assert response.status == status
    assert (await response.json())["message"] == "The runtime call failed."
    assert len(world.agentcore.requests) == 1 and quick == []


async def test_a_json_rpc_error_that_is_not_about_the_environment_is_the_answer(
    world: World, signing_key: SigningKey, quick: list[float]
) -> None:
    """On a first attempt only the refusal that says the runtime gave no response is waited for; another
    JSON-RPC error of the service is passed on as the answer."""
    call = _tool_call(["mcp-tool-error", "echo"])
    response = await world.client.post(MCP, json=call, headers=bearer(make_mcp_token(signing_key)))
    assert response.status == 200 and response.content_type == "application/json"
    assert (await response.json())["error"]["code"] == -32010
    assert len(world.agentcore.requests) == 1 and quick == []


@pytest.mark.parametrize("mode", ["json", "big-json"])
async def test_a_json_answer_of_the_runtime_is_passed_on_whole(
    world: World, signing_key: SigningKey, quick: list[float], mode: str
) -> None:
    """To tell the refusal above the entry reads the beginning of a 200 that is not an event stream. What it
    read is the beginning of what the client gets."""
    call = _tool_call([mode])
    response = await world.client.post(
        MCP, json=call, headers={**bearer(make_mcp_token(signing_key)), "Mcp-Session-Id": SESSION}
    )
    assert response.status == 200 and response.content_type == "application/json"
    answer = await response.json()
    assert answer["result"] == ({"ok": True} if mode == "json" else {"text": "x" * 6000})
    assert len(world.agentcore.requests) == 1 and quick == []


async def test_a_further_attempt_that_fails_in_another_way_is_that_failure(
    world: World, signing_key: SigningKey, quick: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    """Nothing has been sent to the client yet, so what a further attempt fails with is answered the way a
    first attempt's failure is: its status, nothing AWS said."""
    caplog.set_level("INFO", logger="coa_entry")
    response = await world.client.post(
        MCP, json=_tool_call(["no-runtime", "leaky-500", "echo"]), headers=bearer(make_mcp_token(signing_key))
    )
    assert response.status == 500
    text = await response.text()
    assert json.loads(text)["message"] == "The runtime call failed." and ACCOUNT not in text
    assert len(world.agentcore.requests) == 2 and quick == [0.010]
    assert len(_logged(caplog, "agentcore_call_failed")) == 1


async def test_a_client_that_leaves_while_the_entry_waits_for_the_environment_ends_the_attempts(
    make_world: WorldFactory, signing_key: SigningKey, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(module, "_CUT_RESEND_PAUSE_SECONDS", 1.0)
    world = await make_world(guarded=True)
    body = json.dumps(_tool_call(["no-runtime", "echo"])).encode()
    _, writer = await asyncio.open_connection("127.0.0.1", world.port)
    writer.write(
        f"POST {MCP} HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {make_mcp_token(signing_key)}\r\n"
        f"Content-Length: {len(body)}\r\n\r\n".encode()
        + body
    )
    await writer.drain()
    await asyncio.sleep(0.4)  # the refusal has come; the entry is waiting to send again
    assert len(world.agentcore.requests) == 1
    writer.transport.abort()
    await asyncio.sleep(1.6)  # well past the wait
    assert len(world.agentcore.requests) == 1
    assert world.agentcore_body_budget.held_bytes == 0


def test_what_is_written_for_an_environment_that_is_not_there() -> None:
    def written(body: object, *, mcp: bool) -> object:
        farewell = starting_farewell(mcp=mcp, request_body=json.dumps(body).encode())
        if farewell is None:
            return None
        ((name, data),) = _sse_events(farewell.decode())
        return name, json.loads(data)

    assert written({"jsonrpc": "2.0", "id": "c-1", "method": "tools/call"}, mcp=True) == (
        "message",
        {"jsonrpc": "2.0", "id": "c-1", "error": {"code": -32000, "message": STARTING_MESSAGE}},
    )
    assert written({"jsonrpc": "2.0", "method": "notifications/x"}, mcp=True) is None
    flat = {"error": "RuntimeStarting", "message": STARTING_MESSAGE, "requestId": "", "statusCode": 503}
    assert written({"action": "listSessions"}, mcp=False) == (None, flat)
    name, event = written({"query": "q", "stream": True, "requestId": "r"}, mcp=False)  # type: ignore[misc]
    assert name is None and event["type"] == "error" and event["requestId"] == "r"
    assert event["payload"] == {"error": "RuntimeStarting", "message": STARTING_MESSAGE, "statusCode": 503}
    # One sentence, and not the one for an answer that was cut: nothing was interrupted here.
    assert STARTING_MESSAGE != INTERRUPTED_MESSAGE and "runtime" not in STARTING_MESSAGE.lower()


def test_the_starting_message_is_one_the_console_has_a_translation_for() -> None:
    frontend = Path(__file__).resolve().parents[3] / "launchpad" / "frontend" / "src" / "coa"
    if not frontend.is_dir():
        pytest.skip("the console's sources are not next to this tree")
    assert f'RuntimeStarting: "{STARTING_MESSAGE}"' in (frontend / "components/Chat/playground-errors.ts").read_text()
    assert f'"{STARTING_MESSAGE}":' in (frontend / "i18n/messages.zh-CN.ts").read_text()
