# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A Context Manager response that ends before its first event: sent again, inside the call's budget.

Two kinds of test. The first drive the client against scripted responses. The last class runs the
runtime framework the Context Manager is built on (``BedrockAgentCoreApp``) in this process and calls
it with the client, so what the framework does with an entrypoint that ends without an event, or
that raises, is the framework's own behaviour and not this file's idea of it.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from bedrock_agentcore.runtime import BedrockAgentCoreApp
from coa_mcp.clients import context_manager
from coa_mcp.clients.context_manager import (
    RETRY_HINT,
    RUNTIME_SESSION_HEADER,
    STREAM_RETRIES_NOTE,
    ContextManagerClient,
    ContextManagerError,
    cm_call_notes,
)
from coa_mcp.service_mode import DEFAULT_MAX_TIMEOUT_MS
from coa_mcp.tools import execution

_CONFLICT = b'{"message":"RetryableConflictException: Session operation in progress, please retry"}'
_RESULT = {"result": {"tier": 2}, "requestId": "r-1"}

# One scripted response: ("events", [dicts]) for a 200 stream, ("status", code, body) for an HTTP
# error, ("breaks", exc) for a 200 stream that raises while it is read, ("refused", exc) for a
# request that never got a response, ("hangs",) for a 200 stream that never produces anything.
Step = tuple[Any, ...]


class Clock:
    """The client's clock, moved by the test: waits and answers take time without any passing."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.waits: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.now += seconds


def _scripted(steps: list[Step], *, clock: Clock | None = None, takes: tuple[float, ...] = ()):
    """An ``aconnect_sse`` stand-in answering each call with the next step; returns ``(mock, calls)``.

    ``takes``: how long each answer takes on ``clock`` (seconds, by call; 0 where not given). ``calls``
    holds each call's keyword arguments, and under ``"at"`` the clock's time when it was sent.
    """
    calls: list[dict] = []

    @asynccontextmanager
    async def _aconnect_sse(*_args, **kwargs):
        index = len(calls)
        step = steps[index]
        calls.append({**kwargs, "at": clock.now if clock is not None else None})
        if clock is not None and index < len(takes):
            clock.now += takes[index]
        if step[0] == "refused":
            raise step[1]
        response = MagicMock()
        response.status_code = step[1] if step[0] == "status" else 200
        response.aread = AsyncMock(return_value=step[2] if step[0] == "status" else b"")
        source = MagicMock()
        source.response = response

        async def _aiter_sse():
            if step[0] == "breaks":
                raise step[1]
            if step[0] == "hangs":
                await asyncio.Event().wait()
            for data in step[1] if step[0] == "events" else []:
                event = MagicMock()
                event.json.return_value = data
                yield event

        source.aiter_sse = _aiter_sse
        yield source

    return _aconnect_sse, calls


def _client() -> ContextManagerClient:
    return ContextManagerClient(
        runtime_arn="arn:aws:bedrock-agentcore:us-east-1:123:runtime/cm-abc",
        region="us-east-1",
    )


def _query(timeout_ms: int | None = 30000) -> dict:
    options: dict[str, Any] = {"maxResults": 100}
    if timeout_ms is not None:
        options["timeoutMs"] = timeout_ms
    return {"query": "total of the paid orders", "namespace": "ns", "options": options, "entryHint": "mcp"}


@pytest.fixture
def clock(monkeypatch) -> Clock:
    """The client's clock and its waits in the test's hands: nothing here takes real time."""
    clock = Clock()
    monkeypatch.setattr(context_manager.time, "monotonic", clock)
    monkeypatch.setattr(context_manager.asyncio, "sleep", clock.sleep)
    return clock


_CUT: Step = ("events", [])
_ANSWER: Step = ("events", [_RESULT])
# What AgentCore answered a call sent 1 s after it had ended the session's environment.
_NO_RUNTIME: Step = (
    "status",
    424,
    b'{"message":"Received error (502) from runtime. Please check your CloudWatch logs for more information."}',
)


@pytest.mark.unit
class TestCutResponseIsSentAgain:
    @pytest.mark.asyncio
    async def test_an_empty_stream_then_a_result_is_the_result(self, clock):
        mock, calls = _scripted([_CUT, _ANSWER], clock=clock)
        payload = _query()
        before = {**payload, "options": dict(payload["options"])}

        with patch("coa_mcp.clients.context_manager.aconnect_sse", mock):
            result = await _client().invoke(payload, "tok", runtime_session_id="s" * 40)

        assert result == _RESULT
        assert len(calls) == 2
        # Same runtime session, same question, same everything but the budget.
        assert [c["headers"][RUNTIME_SESSION_HEADER] for c in calls] == ["s" * 40] * 2
        assert calls[0]["json"] == before
        second = calls[1]["json"]
        assert {**second, "options": {**second["options"], "timeoutMs": 30000}} == before
        # The caller's own payload is not touched.
        assert payload == before
        assert clock.waits == [context_manager._REPLAY_PAUSE_S]

    @pytest.mark.asyncio
    async def test_the_second_attempt_gets_only_what_is_left_of_the_budget(self, clock):
        # The cut is seen 7.9 s into the call (a measured case: 7,964 ms).
        mock, calls = _scripted([_CUT, _ANSWER], clock=clock, takes=(7.9,))

        with patch("coa_mcp.clients.context_manager.aconnect_sse", mock):
            await _client().invoke(_query(30000), "tok")

        # 30 s - 7.9 s used - the pause: never more than the caller's 30 s in all.
        left_ms = calls[1]["json"]["options"]["timeoutMs"]
        assert 21098 <= left_ms <= 21100  # 21.1 s, less float rounding
        assert (calls[1]["at"] - calls[0]["at"]) * 1000 + left_ms <= 30000

    @pytest.mark.asyncio
    async def test_no_runtime_yet_is_waited_out_until_the_new_environment_answers(self, clock):
        """As measured: the cut 1.84 s into the call; the call sent 1 s later was answered 424 after
        4.2 s ("Received error (502) from runtime") and the tool call failed there. The session's new
        environment answered 16 to 19 s after the old one had ended."""
        mock, calls = _scripted([_CUT, _NO_RUNTIME, _NO_RUNTIME, _ANSWER], clock=clock, takes=(1.84, 4.2, 4.0, 3.5))
        notes: dict[str, int] = {}
        holding = cm_call_notes.set(notes)
        try:
            with patch("coa_mcp.clients.context_manager.aconnect_sse", mock):
                result = await _client().invoke(_query(30000), "tok", runtime_session_id="s" * 40)
        finally:
            cm_call_notes.reset(holding)

        assert result == _RESULT
        assert len(calls) == 4
        assert clock.waits == [1.0, 2.0, 2.0]
        # Sent at 0, 2.84, 9.04 and 15.04 s; answered at 18.54 s, inside the caller's 30 s.
        sent_at = [round(c["at"] - calls[0]["at"], 2) for c in calls]
        assert sent_at == [0.0, 2.84, 9.04, 15.04]
        # Each attempt is told how much of the caller's time is left when it starts.
        for call, at in zip(calls[1:], sent_at[1:], strict=True):
            assert abs(call["json"]["options"]["timeoutMs"] - (30000 - at * 1000)) <= 2
        assert [c["headers"][RUNTIME_SESSION_HEADER] for c in calls] == ["s" * 40] * 4
        assert notes == {STREAM_RETRIES_NOTE: 3}

    @pytest.mark.asyncio
    async def test_the_service_endpoints_budget_holds_the_slowest_replacement_measured_with_room(self, clock):
        """The worst of what was measured, all at once: the cut 5 s into the call, 424 after 4 s for every
        attempt until the new environment is there 19 s after the cut, and 4 s for its answer. Under a
        budget of 30 s the attempt that is answered would start with 6 s left - one more refusal, or an
        answer a little slower, and the call would fail. The service endpoint's budget leaves it 21 s."""
        mock, calls = _scripted(
            [_CUT, _NO_RUNTIME, _NO_RUNTIME, _NO_RUNTIME, _ANSWER], clock=clock, takes=(5.0, 4.0, 4.0, 4.0, 4.0)
        )
        with patch("coa_mcp.clients.context_manager.aconnect_sse", mock):
            result = await _client().invoke(_query(DEFAULT_MAX_TIMEOUT_MS), "tok")

        assert result == _RESULT
        assert [round(c["at"] - calls[0]["at"]) for c in calls] == [0, 6, 12, 18, 24]
        assert calls[-1]["json"]["options"]["timeoutMs"] >= 20_000
        # Attempts may begin until 5 s before the end of the call: 35 s after a cut at 5 s, against the 19 s
        # by which a new environment answers (measured).
        last_start_after_the_cut = DEFAULT_MAX_TIMEOUT_MS / 1000 - context_manager._REPLAY_MIN_REMAINING_S - 5.0
        assert last_start_after_the_cut >= 19 + 10

    @pytest.mark.asyncio
    async def test_a_response_cut_again_is_waited_out_too(self, clock):
        # A call that reached AgentCore just as it ended an environment got an empty response within 0.4 s.
        mock, calls = _scripted([_CUT, _CUT, _CUT, _ANSWER], clock=clock, takes=(3.0, 0.4, 0.4, 3.0))

        with patch("coa_mcp.clients.context_manager.aconnect_sse", mock):
            assert await _client().invoke(_query(), "tok") == _RESULT
        assert len(calls) == 4
        assert clock.waits == [1.0, 2.0, 2.0]

    @pytest.mark.asyncio
    async def test_a_conflict_that_outlasts_one_attempts_waits_is_followed_by_another_attempt(self, clock):
        conflicts = [("status", 409, _CONFLICT)] * (len(context_manager._CONFLICT_RETRY_DELAYS_S) + 1)
        mock, calls = _scripted([_CUT, *conflicts, _ANSWER], clock=clock)

        with patch("coa_mcp.clients.context_manager.aconnect_sse", mock):
            assert await _client().invoke(_query(), "tok") == _RESULT
        assert len(calls) == 2 + len(conflicts)

    @pytest.mark.asyncio
    async def test_a_body_that_breaks_off_before_its_first_event_is_the_same_cut(self, clock):
        broke = httpx.RemoteProtocolError("peer closed connection without sending complete message body")
        mock, calls = _scripted([("breaks", broke), _ANSWER], clock=clock)

        with patch("coa_mcp.clients.context_manager.aconnect_sse", mock):
            assert await _client().invoke(_query(), "tok") == _RESULT
        assert len(calls) == 2

    @pytest.mark.asyncio
    async def test_session_conflicts_during_a_further_attempt_are_waited_out(self, clock):
        mock, calls = _scripted([_CUT, ("status", 409, _CONFLICT), ("status", 409, _CONFLICT), _ANSWER], clock=clock)

        with patch("coa_mcp.clients.context_manager.aconnect_sse", mock):
            assert await _client().invoke(_query(), "tok") == _RESULT
        assert len(calls) == 4

    @pytest.mark.asyncio
    async def test_every_attempt_is_signed_anew_with_its_own_body(self, clock, monkeypatch):
        monkeypatch.setenv("AGENTCORE_INBOUND_AUTH", "iam")
        monkeypatch.setattr(context_manager, "current_credentials", lambda: object())
        signed_bodies: list[bytes] = []

        def _sign(*, body, **_kwargs):
            signed_bodies.append(body)
            return {"Authorization": f"signed-{len(signed_bodies)}"}

        monkeypatch.setattr(context_manager, "signed_invocation_headers", _sign)
        mock, calls = _scripted([_CUT, _NO_RUNTIME, _ANSWER], clock=clock, takes=(2.0, 4.0))

        with patch("coa_mcp.clients.context_manager.aconnect_sse", mock):
            assert await _client().invoke(_query(), "user-token") == _RESULT

        # What is sent is what was signed, per attempt; the bodies differ (the budget).
        assert [c["content"] for c in calls] == signed_bodies
        assert len(set(signed_bodies)) == 3
        assert [c["headers"]["Authorization"] for c in calls] == ["signed-1", "signed-2", "signed-3"]

    @pytest.mark.asyncio
    async def test_the_retry_is_counted_for_the_callers_audit_line(self, clock):
        mock, _ = _scripted([_CUT, _ANSWER], clock=clock)
        notes: dict[str, int] = {}
        holding = cm_call_notes.set(notes)
        try:
            with patch("coa_mcp.clients.context_manager.aconnect_sse", mock):
                # In a child task, as the service runtime runs a stock tool: the count must still arrive.
                await asyncio.create_task(_client().invoke(_query(), "tok"))
        finally:
            cm_call_notes.reset(holding)
        assert notes == {STREAM_RETRIES_NOTE: 1}

    @pytest.mark.asyncio
    async def test_no_retry_leaves_no_count(self, clock):
        mock, _ = _scripted([_ANSWER], clock=clock)
        notes: dict[str, int] = {}
        holding = cm_call_notes.set(notes)
        try:
            with patch("coa_mcp.clients.context_manager.aconnect_sse", mock):
                await _client().invoke(_query(), "tok")
        finally:
            cm_call_notes.reset(holding)
        assert notes == {}
        assert clock.waits == []


@pytest.mark.unit
class TestWhenACutResponseIsNotSentAgainOrNoLonger:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("used_s", "timeout_ms"),
        [
            (24.5, 30000),  # 4.5 s left after the pause: under the floor
            (0.5, 6000),  # the caller asked for hardly more than the floor to begin with
            (114.5, None),  # no caller budget: the transport's 120 s is the budget
        ],
    )
    async def test_too_little_budget_left_at_the_cut(self, clock, used_s, timeout_ms):
        mock, calls = _scripted([_CUT, _ANSWER], clock=clock, takes=(used_s,))

        with (
            patch("coa_mcp.clients.context_manager.aconnect_sse", mock),
            pytest.raises(ContextManagerError, match="empty SSE stream") as raised,
        ):
            await _client().invoke(_query(timeout_ms), "tok")

        assert raised.value.status_code == 502
        assert len(calls) == 1
        assert clock.waits == []
        # Still serve being restarted, only with no time left to wait for it: the caller's model is told so.
        assert raised.value.message.endswith(RETRY_HINT)

    @pytest.mark.asyncio
    async def test_a_new_environment_that_does_not_come_in_time_ends_the_call_inside_its_budget(self, clock):
        refusals = [_NO_RUNTIME] * 8
        mock, calls = _scripted([_CUT, *refusals], clock=clock, takes=(2.0, *[4.0] * 8))
        started = clock.now

        with (
            patch("coa_mcp.clients.context_manager.aconnect_sse", mock),
            pytest.raises(ContextManagerError) as raised,
        ):
            await _client().invoke(_query(30000), "tok")

        # Sent again at 3, 9, 15 and 21 s; at 27 s fewer than 5 s would be left, so that was the last.
        assert [round(c["at"] - started) for c in calls] == [0, 3, 9, 15, 21]
        assert clock.now - started <= 30
        assert raised.value.status_code == 503
        assert raised.value.message.endswith(RETRY_HINT)
        # What the last attempt met stays attached, for the log; the caller is not shown AgentCore's text.
        assert isinstance(raised.value.__cause__, ContextManagerError) and raised.value.__cause__.status_code == 424
        assert "runtime" not in raised.value.message

    @pytest.mark.asyncio
    async def test_the_attempts_are_bounded_even_when_the_budget_is_long(self, clock):
        limit = context_manager._REPLAY_MAX_ATTEMPTS
        mock, calls = _scripted([_CUT] * (limit + 5), clock=clock, takes=(0.4,) * (limit + 5))

        with (
            patch("coa_mcp.clients.context_manager.aconnect_sse", mock),
            pytest.raises(ContextManagerError) as raised,
        ):
            await _client().invoke(_query(None), "tok")  # the transport's 120 s

        assert raised.value.status_code == 503
        assert len(calls) == 1 + limit

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "payload",
        [
            {"action": "createSession", "namespace": "ns"},
            {"action": "deleteSession", "sessionId": "s"},
            {"action": "somethingNew", "namespace": "ns"},
            {**_query(), "stream": True},
        ],
    )
    async def test_an_action_not_known_to_be_read_only(self, clock, payload):
        mock, calls = _scripted([_CUT, _ANSWER], clock=clock)

        with (
            patch("coa_mcp.clients.context_manager.aconnect_sse", mock),
            pytest.raises(ContextManagerError, match="empty SSE stream") as raised,
        ):
            await _client().invoke(payload, "tok")
        assert len(calls) == 1
        # Nobody is told to send a call again that may write.
        assert "again" not in raised.value.message

    @pytest.mark.asyncio
    @pytest.mark.parametrize("action", [None, "translate", "kbSearch", "graphTraverse"])
    async def test_every_action_the_tools_send_is_one_that_is_sent_again(self, clock, action):
        payload = {"namespace": "ns", "query": "q"} if action is None else {"action": action, "namespace": "ns"}
        mock, calls = _scripted([_CUT, _ANSWER], clock=clock)

        with patch("coa_mcp.clients.context_manager.aconnect_sse", mock):
            assert await _client().invoke(payload, "tok") == _RESULT
        # No caller budget on these payloads: nothing is added to them.
        assert calls[1]["json"] == payload

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "step",
        [
            ("refused", httpx.ConnectError("no route")),
            ("refused", httpx.RemoteProtocolError("server disconnected without sending a response")),
            ("status", 500, b"boom"),
            ("status", 409, b'{"message":"Resource already exists"}'),
            # 424 is also AgentCore's word for "your code answered 500" (the call ran) and for a runtime
            # that never became healthy: neither is "no environment yet" (see the class below for that one)
            ("status", 424, b'{"message":"Received error (500) from runtime. Please check your CloudWatch logs"}'),
            ("status", 424, b'{"message":"Runtime health check failed or timed out"}'),
            ("events", [{"error": "TimeoutError", "message": "Query resolution timed out", "statusCode": 504}]),
        ],
    )
    async def test_any_other_failure_of_the_first_attempt_is_left_as_it_was(self, clock, step):
        mock, calls = _scripted([step, _ANSWER], clock=clock)

        with patch("coa_mcp.clients.context_manager.aconnect_sse", mock):
            try:
                answer = await _client().invoke(_query(), "tok")
            except ContextManagerError as error:
                assert error.status_code != 503
            else:
                # The Context Manager's own error is an answer: handed on, for the tool layer to raise.
                assert answer["statusCode"] == 504
        assert len(calls) == 1
        assert clock.waits == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("step", "status"),
        [
            (("status", 500, b"boom"), 500),
            (("status", 403, b"no"), 403),
            (("status", 409, b'{"message":"Resource already exists"}'), 409),
            (("refused", httpx.ConnectError("no route")), 502),
        ],
    )
    async def test_any_other_failure_of_a_further_attempt_ends_the_attempts(self, clock, step, status):
        mock, calls = _scripted([_CUT, _NO_RUNTIME, step, _ANSWER], clock=clock)

        with (
            patch("coa_mcp.clients.context_manager.aconnect_sse", mock),
            pytest.raises(ContextManagerError) as raised,
        ):
            await _client().invoke(_query(), "tok")
        assert raised.value.status_code == status
        assert len(calls) == 3

    @pytest.mark.asyncio
    async def test_an_error_the_context_manager_reports_on_a_further_attempt_is_the_answer(self, clock):
        told = {"error": "TimeoutError", "message": "Query resolution timed out", "statusCode": 504}
        mock, calls = _scripted([_CUT, ("events", [told]), _ANSWER], clock=clock)

        with patch("coa_mcp.clients.context_manager.aconnect_sse", mock):
            assert await _client().invoke(_query(), "tok") == told
        assert len(calls) == 2

    @pytest.mark.asyncio
    async def test_a_further_attempt_that_does_not_answer_is_stopped_at_the_budget(self, monkeypatch):
        monkeypatch.setattr(context_manager, "_REPLAY_MIN_REMAINING_S", 0.05)
        monkeypatch.setattr(context_manager, "_REPLAY_PAUSE_S", 0.0)
        mock, calls = _scripted([_CUT, ("hangs",)])
        started = time.monotonic()

        with (
            patch("coa_mcp.clients.context_manager.aconnect_sse", mock),
            pytest.raises(ContextManagerError, match="timed out") as raised,
        ):
            # The outer limit is the test's own: without the bound under test the call would never return.
            await asyncio.wait_for(_client().invoke(_query(300), "tok"), timeout=5)

        assert raised.value.status_code == 504
        assert len(calls) == 2
        assert raised.value.message.endswith(RETRY_HINT)
        # The caller's whole budget was 0.3 s; the transport's own timeout is 120 s.
        assert time.monotonic() - started < 2.0


@pytest.mark.unit
class TestTheFirstAttemptMeetsNoEnvironment:
    """A call that arrives just after AgentCore ended the session's idle environment is not cut: it is
    refused, 424 "Received error (502) from runtime", 5 to 7 s later (measured). That refusal counts as
    "no environment yet" on a first attempt too, not only after a cut."""

    @pytest.mark.asyncio
    async def test_a_first_attempt_refused_for_want_of_an_environment_is_sent_again(self, clock):
        mock, calls = _scripted([_NO_RUNTIME, _ANSWER], clock=clock, takes=(5.1, 14.0))
        notes: dict[str, int] = {}
        holding = cm_call_notes.set(notes)
        try:
            with patch("coa_mcp.clients.context_manager.aconnect_sse", mock):
                result = await _client().invoke(_query(DEFAULT_MAX_TIMEOUT_MS), "tok", runtime_session_id="s" * 40)
        finally:
            cm_call_notes.reset(holding)

        assert result == _RESULT
        assert len(calls) == 2 and clock.waits == [1.0]
        assert [c["headers"][RUNTIME_SESSION_HEADER] for c in calls] == ["s" * 40] * 2
        # The same question; the second attempt is told what is left of the caller's time.
        first, second = (c["json"] for c in calls)
        assert {**second, "options": {**second["options"], "timeoutMs": DEFAULT_MAX_TIMEOUT_MS}} == first
        assert abs(second["options"]["timeoutMs"] - (DEFAULT_MAX_TIMEOUT_MS - 6100)) <= 2
        # Counted for the audit line under the name the cut's attempts are counted under.
        assert notes == {STREAM_RETRIES_NOTE: 1}

    @pytest.mark.asyncio
    async def test_the_service_endpoints_budget_holds_the_slowest_replacement_measured(self, clock):
        """The worst of what was measured, all at once: the first refusal after 7.2 s, 424 after 4 s for
        every attempt until the new environment is there 19 s after the old one ended (the call arrived
        just after that), and 4 s for its answer."""
        mock, calls = _scripted(
            [_NO_RUNTIME, _NO_RUNTIME, _NO_RUNTIME, _ANSWER], clock=clock, takes=(7.2, 4.0, 4.0, 4.0)
        )
        with patch("coa_mcp.clients.context_manager.aconnect_sse", mock):
            result = await _client().invoke(_query(DEFAULT_MAX_TIMEOUT_MS), "tok")

        assert result == _RESULT
        assert clock.waits == [1.0, 2.0, 2.0]
        sent_at = [round(c["at"] - calls[0]["at"], 1) for c in calls]
        assert sent_at == [0.0, 8.2, 14.2, 20.2]  # the one that is answered starts after the 19 s
        assert calls[-1]["json"]["options"]["timeoutMs"] >= 20_000

    @pytest.mark.asyncio
    async def test_an_environment_that_does_not_come_ends_the_call_inside_its_budget_in_our_words(self, clock):
        mock, calls = _scripted([_NO_RUNTIME] * 9, clock=clock, takes=(5.0, *[4.0] * 8))
        started = clock.now

        with (
            patch("coa_mcp.clients.context_manager.aconnect_sse", mock),
            pytest.raises(ContextManagerError) as raised,
        ):
            await _client().invoke(_query(30000), "tok")

        # Sent again at 6, 12 and 18 s; at 24 s it is refused and 5 s would no longer be left after the pause.
        assert [round(c["at"] - started) for c in calls] == [0, 6, 12, 18, 24]
        assert clock.now - started <= 30
        assert raised.value.status_code == 503
        assert raised.value.message.endswith(RETRY_HINT)
        # The caller - an agent's model - reads nothing AgentCore wrote.
        for word in ("runtime", "CloudWatch", "424", "502"):
            assert word not in raised.value.message
        assert isinstance(raised.value.__cause__, ContextManagerError) and raised.value.__cause__.status_code == 424

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("used_s", "timeout_ms"),
        [(24.5, 30000), (0.5, 6000), (114.5, None)],
    )
    async def test_too_little_budget_left_at_the_refusal(self, clock, used_s, timeout_ms):
        mock, calls = _scripted([_NO_RUNTIME, _ANSWER], clock=clock, takes=(used_s,))

        with (
            patch("coa_mcp.clients.context_manager.aconnect_sse", mock),
            pytest.raises(ContextManagerError) as raised,
        ):
            await _client().invoke(_query(timeout_ms), "tok")

        assert len(calls) == 1 and clock.waits == []
        assert raised.value.status_code == 503
        assert raised.value.message.endswith(RETRY_HINT)
        assert "CloudWatch" not in raised.value.message and "from runtime" not in raised.value.message

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "payload",
        [
            {"action": "createSession", "namespace": "ns"},
            {"action": "deleteSession", "sessionId": "s"},
            {"action": "somethingNew", "namespace": "ns"},
            {**_query(), "stream": True},
        ],
    )
    async def test_a_call_not_known_to_read_only_is_sent_once_and_told_in_our_words(self, clock, payload):
        mock, calls = _scripted([_NO_RUNTIME, _ANSWER], clock=clock)

        with (
            patch("coa_mcp.clients.context_manager.aconnect_sse", mock),
            pytest.raises(ContextManagerError) as raised,
        ):
            await _client().invoke(payload, "tok")
        assert len(calls) == 1 and clock.waits == []
        assert raised.value.status_code == 503
        # Nobody is told to send a call again that may write, and nobody reads AgentCore's sentence.
        assert "again" not in raised.value.message
        assert "CloudWatch" not in raised.value.message and "from runtime" not in raised.value.message

    @pytest.mark.asyncio
    async def test_a_cut_after_the_refusal_and_a_refusal_after_the_cut_are_one_wait(self, clock):
        """Whatever the first attempt met, the attempts after it wait out the same three things."""
        mock, calls = _scripted(
            [_NO_RUNTIME, _CUT, ("status", 409, _CONFLICT), *[("status", 409, _CONFLICT)] * 4, _NO_RUNTIME, _ANSWER],
            clock=clock,
        )
        with patch("coa_mcp.clients.context_manager.aconnect_sse", mock):
            assert await _client().invoke(_query(None), "tok") == _RESULT
        assert len(calls) == 9

    @pytest.mark.asyncio
    async def test_the_wait_leaves_a_line_for_each_step(self, clock):
        from structlog.testing import capture_logs

        mock, _calls = _scripted([_NO_RUNTIME, _NO_RUNTIME, _ANSWER], clock=clock, takes=(5.0, 4.0, 3.0))
        client = _client()
        with capture_logs() as logs, patch("coa_mcp.clients.context_manager.aconnect_sse", mock):
            await client.invoke(_query(DEFAULT_MAX_TIMEOUT_MS), "tok")
        events = [entry["event"] for entry in logs]
        assert events == [
            "cm_invoke_error",
            "cm_invoke_not_ready",
            "cm_invoke_error",
            "cm_invoke_replay_refused",
            "cm_invoke_stream_cut_recovered",
        ]
        first = logs[1]
        assert (first["retry"], first["status"], first["elapsed_ms"]) == (True, 424, 5000)
        recovered = logs[-1]
        assert (recovered["attempts"], recovered["first"], recovered["total_ms"]) == (2, "refused", 15000)
        # Nothing AgentCore wrote is in the lines about the wait.
        assert "CloudWatch" not in str(logs[1]) + str(logs[3]) + str(logs[4])

    @pytest.mark.asyncio
    async def test_giving_up_leaves_its_line(self, clock):
        from structlog.testing import capture_logs

        mock, _calls = _scripted([_NO_RUNTIME] * 9, clock=clock, takes=(5.0, *[4.0] * 8))
        with (
            capture_logs() as logs,
            patch("coa_mcp.clients.context_manager.aconnect_sse", mock),
            pytest.raises(ContextManagerError),
        ):
            await _client().invoke(_query(30000), "tok")
        (given_up,) = [entry for entry in logs if entry["event"] == "cm_invoke_stream_cut_not_recovered"]
        assert (given_up["attempts"], given_up["first"]) == (4, "refused")


def _framework_app(behaviours: list[str]) -> tuple[BedrockAgentCoreApp, list[dict]]:
    """The Context Manager's runtime framework with an entrypoint that does, per call, the next of ``behaviours``."""
    app = BedrockAgentCoreApp()
    seen: list[dict] = []

    @app.entrypoint
    async def invoke(payload: dict, context=None):
        behaviour = behaviours[len(seen)]
        seen.append(payload)
        if behaviour == "ends without an event":
            return
        if behaviour == "raises":
            raise RuntimeError("table secret_ledger not found at 10.0.0.7")
        yield {"result": {"rows": 1}, "requestId": "r-2"}

    return app, seen


def _client_of(app: BedrockAgentCoreApp) -> ContextManagerClient:
    client = _client()
    client._url = "http://context-manager.test/invocations"
    client._client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), timeout=10)
    return client


@pytest.mark.unit
class TestAgainstTheRuntimeFramework:
    @pytest.mark.asyncio
    async def test_an_entrypoint_that_ends_without_an_event_is_what_the_client_calls_a_cut(self, clock):
        app, seen = _framework_app(["ends without an event", "answers"])
        client = _client_of(app)
        try:
            result = await client.invoke(_query(), "tok")
        finally:
            await client.close()

        assert result == {"result": {"rows": 1}, "requestId": "r-2"}
        assert len(seen) == 2
        assert seen[0]["query"] == seen[1]["query"]

    @pytest.mark.asyncio
    async def test_an_exception_out_of_the_entrypoint_is_a_failure_and_its_text_stays_inside(self, clock):
        app, seen = _framework_app(["raises"])
        client = _client_of(app)
        try:
            with pytest.raises(ContextManagerError) as raised:
                await execution.execute_query(client, "q", "ns", {"userId": "u"}, "tok")
        finally:
            await client.close()

        assert raised.value.status_code == 502
        assert "secret_ledger" not in raised.value.message
        assert "10.0.0.7" not in raised.value.message
        # An event did arrive, so nothing was sent again.
        assert len(seen) == 1
