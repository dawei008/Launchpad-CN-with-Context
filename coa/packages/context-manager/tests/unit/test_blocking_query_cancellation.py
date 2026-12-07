# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A cancellation on the blocking query path leaves a line, and never an open response without an event.

Two different things raise ``CancelledError`` where the query is awaited. The request's own task being
cancelled (the caller went away, the runtime is stopping): nobody is left to answer, and the log line
is the only record that the request ended there. And a cancellation that comes out of the resolution
while nobody cancelled the request: the caller is still waiting, and the runtime framework ends a
response only on a result or an exception, so without one the response stays open until the caller's
own timeout.
"""

from __future__ import annotations

import asyncio
import threading
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import structlog
from bedrock_agentcore.runtime import BedrockAgentCoreApp
from coa_serve import main as main_mod
from coa_serve.models import ConfidenceScore, InvokeRequest, InvokeResponse, QueryResult, TraceStep

pytestmark = pytest.mark.unit


def _request() -> InvokeRequest:
    return InvokeRequest(query="total of the paid orders", namespace="ns")


def _recorder() -> MagicMock:
    recorder = MagicMock()
    recorder.failed = AsyncMock()
    recorder.answered = AsyncMock()
    return recorder


def _orchestrator(resolve) -> MagicMock:
    orchestrator = MagicMock()
    orchestrator.resolve = AsyncMock(side_effect=resolve)
    return orchestrator


@pytest.fixture
def orchestrator_slot():
    saved = main_mod._orchestrator
    yield
    main_mod._orchestrator = saved


async def _events(recorder: MagicMock | None = None) -> list[dict]:
    return [event async for event in main_mod._handle_blocking_query(_request(), "req-1", recorder)]


def _named(logs: list[dict], event: str) -> list[dict]:
    return [entry for entry in logs if entry["event"] == event]


class TestTheRequestItselfIsCancelled:
    async def test_it_leaves_a_line_and_the_trace_and_the_cancellation_goes_on(self, orchestrator_slot) -> None:
        running = asyncio.Event()

        async def resolve(request, **kwargs):
            running.set()
            await asyncio.sleep(3600)

        main_mod._orchestrator = _orchestrator(resolve)
        recorder = _recorder()
        with structlog.testing.capture_logs() as logs:
            task = asyncio.create_task(_events(recorder))
            await asyncio.wait_for(running.wait(), timeout=5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        (line,) = _named(logs, "orchestrator_cancelled")
        assert line["request_id"] == "req-1"
        assert line["log_level"] == "warning"
        assert isinstance(line["total_ms"], int)
        recorder.abandoned.assert_called_once()
        recorder.failed.assert_not_awaited()
        assert not _named(logs, "orchestrator_cancelled_internally")


class TestACancellationOutOfTheResolution:
    async def test_it_is_answered_as_a_failure_with_a_line_and_a_trace(self, orchestrator_slot) -> None:
        async def resolve(request, **kwargs):
            raise asyncio.CancelledError

        main_mod._orchestrator = _orchestrator(resolve)
        recorder = _recorder()
        with structlog.testing.capture_logs() as logs:
            [event] = await _events(recorder)

        assert (event["error"], event["statusCode"], event["requestId"]) == ("InternalError", 500, "req-1")
        assert event["message"] == "Query resolution failed"
        (line,) = _named(logs, "orchestrator_cancelled_internally")
        assert (line["request_id"], line["log_level"]) == ("req-1", "error")
        recorder.failed.assert_awaited_once()
        assert recorder.failed.await_args.kwargs["error_type"] == "InternalError"
        recorder.abandoned.assert_not_called()

    async def test_a_task_the_resolution_awaited_being_cancelled_is_the_same(self, orchestrator_slot) -> None:
        async def resolve(request, **kwargs):
            inner = asyncio.ensure_future(asyncio.sleep(3600))
            await asyncio.sleep(0)
            inner.cancel()
            await inner

        main_mod._orchestrator = _orchestrator(resolve)
        [event] = await _events()
        assert event["statusCode"] == 500

    async def test_a_result_is_still_a_result(self, orchestrator_slot) -> None:
        async def resolve(request, **kwargs):
            return InvokeResponse(
                result=QueryResult(
                    tier=2,
                    confidence=ConfidenceScore(score=0.9, rationale="r"),
                    trace=[TraceStep(step="s", status="success", duration_ms=0)],
                    metadata={},
                )
            )

        main_mod._orchestrator = _orchestrator(resolve)
        with structlog.testing.capture_logs() as logs:
            [event] = await _events()
        assert event["requestId"] == "req-1"
        assert event["result"]["tier"] == 2
        assert not _named(logs, "orchestrator_cancelled")
        assert not _named(logs, "orchestrator_cancelled_internally")

    async def test_through_the_runtime_framework_the_response_ends_with_the_error(self, orchestrator_slot) -> None:
        """Over HTTP, as a caller sees it: the response ends, and not by the caller's timeout."""

        async def resolve(request, **kwargs):
            raise asyncio.CancelledError

        main_mod._orchestrator = _orchestrator(resolve)
        app = BedrockAgentCoreApp()

        @app.entrypoint
        async def invoke(payload: dict, context=None):
            async for event in main_mod._handle_blocking_query(_request(), "req-1"):
                yield event

        answers: list[httpx.Response] = []

        async def call() -> None:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), timeout=10) as client:
                answers.append(await client.post("http://serve.test/invocations", json={}))

        # In a thread of its own, left behind if it never returns: a response that stays open cannot be
        # cancelled from here (the framework's reader is blocked in a thread), and the test must fail, not hang.
        caller = threading.Thread(target=lambda: asyncio.run(call()), daemon=True)
        caller.start()
        await asyncio.to_thread(caller.join, 10)

        assert answers, "the response did not end"
        (response,) = answers
        assert response.status_code == 200
        assert response.text.startswith("data: ")
        assert '"statusCode": 500' in response.text
        assert '"error": "InternalError"' in response.text
