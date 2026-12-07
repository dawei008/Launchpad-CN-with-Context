"""a failed turn tells its sender nothing an upstream wrote.

The soak twins of the chat fault walks check two cells (`v1_turn@runtime_bedrock_5xx_frame`,
`v1_turn@runtime_throttle_frame`: the 502 `agent.runtime_error` of `/v1 …/invoke` must not carry
the runtime's frame text, botocore framing included); this file is every way the Runtime
seam fails × every entrance a turn is sent on. What must not happen:

* `/v1 …/invoke-stream` and Chat putting `f"{type(exc).__name__}: {exc}"` into the `error`
  event for anything that is not an `AppError` — botocore's whole sentence for an AWS answer
  (the role ARN, the account, the instance id, the operation), the endpoint URL with the
  runtime ARN for a transport failure — while the sync `/v1` twin masks the same failure;
  the transcript row and the turn event log would keep that text, and the history and a
  reattach replay it;
* the SDK's terminal error frame reaching the caller as text on any of the four entrances;
* the console's test invoke — a business user's to call — answering the AWS message;
* a failed role assumption answering the STS sentence on `/v1`.

Hermetic: a fake data plane behind the real routes and the real invoke chain.
"""

from __future__ import annotations

import json
import logging

import pytest
from botocore.exceptions import ClientError, ReadTimeoutError

import app.routers.agents as agents_router
import app.services.invoke as invoke_service
from app.core.db import SessionLocal
from app.core.errors import AppError
from app.models.ledger import Agent
from app.services.agentcore import runtime as rt
from app.services.turn_errors import turn_failure
from tests import accounts
from tests.test_chat_api import make_active_agent

ACCOUNT = "123456789012"
ROLE = f"arn:aws-cn:sts::{ACCOUNT}:assumed-role/launchpad-host-role-t1/i-0abc12345"
RUNTIME = f"arn:aws-cn:bedrock-agentcore:cn-northwest-1:{ACCOUNT}:runtime/rt-abc"
ENDPOINT = f"https://bedrock-agentcore.cn-northwest-1.amazonaws.com.cn/runtimes/{RUNTIME}"
AWS_TEXT = (f"User: {ROLE} is not authorized to perform: bedrock-agentcore:InvokeAgentRuntime "
            f"on resource: {RUNTIME}")
FRAME_TEXT = ("An error occurred (ThrottlingException) when calling the ConverseStream "
              f"operation (reached max retries: 4): Too many requests for {RUNTIME}, "
              "RequestId: 0f1e2d3c-aaaa-bbbb-cccc-121212121212 api_key=sk-live-777")
A2A_REASON = f"RuntimeError: no workload access token for {ROLE}"
# What AgentCore answers a turn sent while it replaces the session's idle environment:
# the `error` event of Chat and of `/v1` must not carry it.
NOT_READY_TEXT = ("Received error (502) from runtime. "
                  "Please check your CloudWatch logs for more information.")

#: nothing of these may reach the sender of a turn: the account, any ARN, the role, botocore's
#: framing, the operation and service names, a request id, an endpoint host, a credential
UPSTREAM_MARKS = (
    ACCOUNT, "arn:aws", "assumed-role", "launchpad-host-role", "i-0abc12345",
    "An error occurred", "InvokeAgentRuntime", "AssumeRole", "ConverseStream", "RequestId",
    "0f1e2d3c", "amazonaws", "is not authorized", "Too many requests", "sk-live-777",
    "Traceback", "wrapper failed", "no workload access token",
    "Received error", "CloudWatch", "RuntimeClientError", "from runtime",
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


def _client_error(code: str, operation: str = "InvokeAgentRuntime") -> ClientError:
    return ClientError(
        {"Error": {"Code": code, "Message": AWS_TEXT},
         "ResponseMetadata": {"RequestId": "0f1e2d3c-req", "HTTPStatusCode": 400}},
        operation,
    )


class Plane:
    """The Runtime data plane failing in one of the ways it fails."""

    def __init__(self, shape: str) -> None:
        self.shape = shape

    def invoke_agent_runtime(self, **_kw):
        shape = self.shape
        if shape == "aws_mapped":
            raise _client_error("AccessDeniedException")
        if shape == "assume_role":
            raise _client_error("AccessDenied", "AssumeRole")
        if shape == "aws_unmapped":
            raise _client_error("InternalServerException")
        if shape == "runtime_not_ready":
            raise ClientError(
                {"Error": {"Code": "RuntimeClientError", "Message": NOT_READY_TEXT},
                 "ResponseMetadata": {"RequestId": "0f1e2d3c-req", "HTTPStatusCode": 424}},
                "InvokeAgentRuntime",
            )
        if shape == "transport":
            raise ReadTimeoutError(endpoint_url=ENDPOINT)
        if shape == "local":
            raise RuntimeError(f"wrapper failed for {RUNTIME} as {ROLE}")
        if shape == "a2a_failed":
            task = {"jsonrpc": "2.0", "id": "1", "result": {
                "kind": "task", "status": {"state": "failed", "message": {
                    "role": "agent", "parts": [{"kind": "text", "text": A2A_REASON}]}}}}
            return {"response": _Stream([json.dumps(task).encode()])}
        if shape == "ok":
            return {
                "response": _Stream([b'data: {"event": "delta", "text": "ok"}',
                                     b'data: {"event": "complete", "result": "ok"}']),
                "contentType": "text/event-stream",
            }
        assert shape == "frame", shape
        frame = {"error": FRAME_TEXT, "error_type": "EventStreamError",
                 "message": "An error occurred during streaming"}
        return {
            "response": _Stream([b'data: {"event": "delta", "text": "hel"}',
                                 b"data: " + json.dumps(frame).encode()]),
            "contentType": "text/event-stream; charset=utf-8",
        }


#: shape → (status, code, detail) of the envelope; None where a sync entrance leaves the
#: failure the documented bare 500 (api.md "Errors") and a stream says `agent.turn_failed`
EXPECTED: dict[str, tuple[int, str, dict] | None] = {
    "aws_mapped": (403, "aws.access_denied", {"aws_error_code": "AccessDeniedException"}),
    "assume_role": (502, "workspace.assume_role_failed", {"aws_error_code": "AccessDenied"}),
    "aws_unmapped": None,
    "transport": (504, "aws.timeout", {"error_type": "ReadTimeoutError"}),
    "local": None,
    "frame": (502, "agent.runtime_error",
              {"error_type": "EventStreamError", "transient": True}),
    "a2a_failed": (502, "agent.invoke_failed", {"state": "failed"}),
    # the turn was sent again for as long as the wait allows (`rt.NOT_READY_WINDOW_S`: at
    # +1 s, then every 2 s while the refusals come back at once — 15 further attempts)
    "runtime_not_ready": (503, "agent.runtime_starting", {"transient": True, "sent_again": 15}),
}
STREAM_ONLY = {
    "aws_unmapped": ("agent.turn_failed",
                     {"error_type": "ClientError", "aws_error_code": "InternalServerException"}),
    "local": ("agent.turn_failed", {"error_type": "RuntimeError"}),
}


def _agent(shape: str) -> str:
    agent_id = make_active_agent(method="zip_runtime", name=f"quiet-{shape.replace('_', '-')}")
    if shape == "a2a_failed":
        db = SessionLocal()
        try:
            row = db.get(Agent, agent_id)
            row.spec = {**(row.spec or {}), "protocol": "a2a"}
            db.commit()
        finally:
            db.close()
    return agent_id


def _clean(text: str, where: str) -> None:
    leaked = [mark for mark in UPSTREAM_MARKS if mark in text]
    assert leaked == [], (where, leaked, text[-400:])


def _error_event(sse: str, where: str) -> dict:
    """The data of the stream's terminal `error` event."""
    blocks = [b for b in sse.split("\n\n") if "event: error" in b]
    assert len(blocks) == 1, (where, sse[-400:])
    data = next(line[5:] for line in blocks[0].splitlines() if line.startswith("data:"))
    return json.loads(data)


def _assert_envelope(body: dict, shape: str, where: str, *, stream: bool) -> None:
    expected = EXPECTED[shape]
    if expected is None:
        assert stream, where
        code, detail = STREAM_ONLY[shape]
    else:
        _status, code, detail = expected
    assert (body["code"], body["detail"]) == (code, detail), (where, body)
    assert body["message"] and "\n" not in body["message"], (where, body)


@pytest.fixture
def seam(monkeypatch):
    # the wait for an environment that is not there yet (`runtime_not_ready`) runs on a clock
    # that only its own sleeps move
    now = [0.0]
    monkeypatch.setattr(rt, "_ready_clock", lambda: now[0])
    monkeypatch.setattr(rt, "_ready_sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))

    def arm(shape: str) -> None:
        monkeypatch.setattr(invoke_service, "data_client", lambda _ws=None: Plane(shape))

    return arm


@pytest.mark.parametrize("shape", sorted(EXPECTED))
@pytest.mark.parametrize("route", ["/v1/agents/{id}/invoke", "/api/agents/{id}/invoke"])
def test_a_sync_entrance_answers_an_envelope_without_upstream_text(client, seam, shape, route):
    seam(shape)
    agent_id = _agent(shape)
    headers = accounts.v1_headers() if route.startswith("/v1") else {}
    where = f"{route} @ {shape}"
    expected = EXPECTED[shape]
    if expected is None:
        # the documented bare 500: the exception escapes the handlers, so the caller is
        # sent the server's fixed "Internal Server Error" and the traceback goes to the log
        with pytest.raises((ClientError, RuntimeError)):
            client.post(route.format(id=agent_id), json={"prompt": "hi"}, headers=headers)
        return
    res = client.post(route.format(id=agent_id), json={"prompt": "hi"}, headers=headers)
    assert res.status_code == expected[0], (where, res.text)
    _clean(res.text, where)
    _assert_envelope(res.json(), shape, where, stream=False)


@pytest.mark.parametrize("shape", sorted(EXPECTED))
def test_the_v1_stream_ends_on_an_error_event_without_upstream_text(client, seam, shape):
    seam(shape)
    agent_id = _agent(shape)
    res = client.post(f"/v1/agents/{agent_id}/invoke-stream", json={"prompt": "hi"},
                      headers=accounts.v1_headers())
    where = f"/v1 invoke-stream @ {shape}"
    assert res.status_code == 200, (where, res.text)
    _clean(res.text, where)
    _assert_envelope(_error_event(res.text, where), shape, where, stream=True)


@pytest.mark.parametrize("shape", sorted(EXPECTED))
def test_chat_its_history_and_its_reattach_carry_no_upstream_text(client, seam, shape):
    """The console's Chat turn — and what it leaves behind: the transcript's `error` row and
    the turn event log are written from the same event."""
    seam(shape)
    agent_id = _agent(shape)
    sid = "q" * 36
    res = client.post(f"/api/chat/{agent_id}", json={"prompt": "hi", "session_id": sid})
    where = f"chat @ {shape}"
    assert res.status_code == 200, (where, res.text)
    _clean(res.text, where)
    told = _error_event(res.text, where)
    _assert_envelope(told, shape, where, stream=True)

    history = client.get(f"/api/chat/{agent_id}/history", params={"session_id": sid})
    assert history.status_code == 200, history.text
    _clean(history.text, f"history after {where}")
    rows = [m for m in history.json()["messages"] if m["role"] == "error"]
    assert [m["text"] for m in rows] == [told["message"]], rows

    replay = client.get(f"/api/chat/{agent_id}/sessions/{sid}/turns/1/stream",
                        params={"from": 0})
    assert replay.status_code == 200, replay.text
    _clean(replay.text, f"reattach after {where}")
    assert _error_event(replay.text, where) == told


@pytest.mark.parametrize("route", ["/api/agents/{id}/invoke", "/api/chat/{id}"])
def test_an_aws_failure_before_the_chain_is_masked_on_a_console_turn_entrance(
    client, monkeypatch, route
):
    """The handlers' half of the rule: an AWS answer raised by the route before the shared
    chain runs (the attachment upload) is the same generic sentence — a turn entrance answers
    like `/v1`, whoever raised."""
    import app.routers.chat as chat_router

    def refused(*_a, **_k):
        raise _client_error("AccessDeniedException", "PutObject")

    monkeypatch.setattr(agents_router, "prepare_attachments", refused)
    monkeypatch.setattr(chat_router, "prepare_attachments", refused)
    agent_id = _agent("aws_mapped")
    res = client.post(route.format(id=agent_id), json={"prompt": "hi"})
    assert res.status_code == 403, res.text
    _clean(res.text, route)
    assert res.json() == {
        "code": "aws.access_denied", "message": "AWS access denied",
        "detail": {"aws_error_code": "AccessDeniedException"},
    }


def test_what_the_exception_said_goes_to_the_log_bounded_and_redacted(caplog):
    """The operator's copy: one WARNING on `launchpad.turn` with the agent, the conversation
    and the text — credential pairs redacted, the traceback for a failure no sentence names."""
    frame = rt.sdk_stream_error({"error": FRAME_TEXT, "error_type": "EventStreamError",
                                 "message": "An error occurred during streaming"})
    with caplog.at_level(logging.WARNING, logger="launchpad.turn"):
        told = turn_failure(frame, agent_id="agent-1", session_id="session-1")
        local = turn_failure(RuntimeError("wrapper failed"), agent_id="agent-1")
    assert (told.status_code, told.code) == (502, "agent.runtime_error")
    assert told.message == "the agent's runtime reported an error (EventStreamError)"
    assert (local.status_code, local.code) == (502, "agent.turn_failed")
    first, second = caplog.records
    line = first.getMessage()
    assert "agent-1" in line and "session-1" in line and "agent.runtime_error" in line
    assert "ThrottlingException" in line and RUNTIME in line
    assert "sk-live-777" not in line and "api_key=[redacted]" in line
    assert first.exc_info is None
    assert second.exc_info and second.exc_info[0] is RuntimeError


def test_an_app_error_is_the_platforms_own_sentence_and_passes_unchanged(caplog):
    refusal = AppError("chat.session_ended", "this conversation has ended", status_code=409)
    with caplog.at_level(logging.WARNING, logger="launchpad.turn"):
        assert turn_failure(refusal) is refusal
    assert caplog.records == []


@pytest.mark.parametrize(
    "error_type, kept",
    [("ReadTimeout", "ReadTimeout"),
     ("botocore.errorfactory.ThrottlingException", "botocore.errorfactory.ThrottlingException"),
     (f"denied for {ROLE}", None), ("x" * 200, None), ("", None), (None, None)],
)
def test_a_frames_error_type_is_kept_only_as_a_class_name(error_type, kept):
    """`error_type` is the runtime's to write: it is echoed when it is an exception class
    name and dropped when it is text."""
    exc = rt.SdkStreamError("runtime returned error: x", error_type=error_type,
                            detail={"error": AWS_TEXT, "message": "m"})
    told = turn_failure(exc)
    assert told.detail.get("error_type") == kept
    assert set(told.detail) <= {"error_type", "transient"}
    _clean(json.dumps(told.detail) + told.message, "error_type")
