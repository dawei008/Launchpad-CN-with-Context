# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""HTTP client for invoking the Context Manager AgentCore Runtime.

The MCP server is a thin protocol adapter. Execution tools (query,
translate_sparql, rag_retrieval, graph_traversal) delegate to the Context
Manager via its AgentCore invocations endpoint. This avoids duplicating
DB/Neptune/OpenSearch/Bedrock access in the MCP runtime.

Runtime session affinity: AgentCore starts a new runtime session (fresh microVM, cold start plus the CM's
lazy initialization) for every invocation without ``X-Amzn-Bedrock-AgentCore-Runtime-Session-Id``. The tool
layer passes a stable id per MCP session (``derive_runtime_session_id``), so consecutive tool calls reuse one
warm CM microVM. The id only selects the microVM; the payload, and so the request's semantics, is unchanged.

Two failures are sent again here, inside the call's own budget, until the session's new microVM answers:
a response that starts and then ends without an event (``_StreamCutError``), and AgentCore's refusal of a
call for which it had no microVM to give it to (``_NotReadyError``); see ``_REPLAYABLE_ACTIONS``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from contextvars import ContextVar
from urllib.parse import quote

import httpx
import structlog
from coa_common.agentcore_inbound import (
    INBOUND_AUTH_IAM,
    current_credentials,
    inbound_auth_mode,
    signed_invocation_headers,
)
from coa_common.partition import agentcore_data_plane_endpoint
from httpx_sse import aconnect_sse

logger = structlog.get_logger(__name__)

# AgentCore invocation timeout. No API Gateway in this path, so no 30s cap.
# TODO: 120s is BELOW serve's RESOLVE_TIMEOUT_S (170s), so this aborts while serve
# still works — agentic p50 is ~141s. Raising it needs an infra value + MCP retest.
_INVOKE_TIMEOUT_S = int(os.environ.get("CM_INVOKE_TIMEOUT_S", "120"))

RUNTIME_SESSION_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id"
_RUNTIME_SESSION_ID_PREFIX = "coa-mcp-"

# AgentCore answers 409 RetryableConflictException ("Session operation in progress,
# please retry") while it provisions or tears down the session's microVM. With a
# shared runtime session id, the parallel tool calls an agent fires on a fresh MCP
# session can all land in that window. The request never reached the CM, so a short
# backoff retry is safe (no double execution). Attempts are bounded so a stuck
# session still fails fast relative to the invoke timeout.
_CONFLICT_RETRY_DELAYS_S = (0.25, 0.5, 1.0, 2.0)

# A response that started (2xx) and ended before its first event. The CM's entrypoint always
# yields one: a result, or an error with a status (an exception that escapes it reaches the
# caller as an event too). So an eventless end is the response being cut after its headers
# were sent, from outside the CM's process: AgentCore ends a session's microVM when it has
# been idle for the runtime's idle time (900 s for the CM) and when it reaches its maximum
# lifetime, and a call that the old microVM has not answered by then is lost this way.
#
# The microVM is ended about 912 s after the session's last activity, and a call that
# arrives from about 907 s on is still given to it. A new microVM answers 7 to 19 s after
# the old one ended. A call sent in between gets one of three things: it is held until the
# new one answers; or 424 ("Received error (502) from runtime") after 4 s; or, again, a
# response without an event.
#
# Such a call is sent again, until the session's new microVM answers, when all of this holds:
#   * it is one of the actions below. They read only (a query runs a SELECT the CM's firewall
#     admitted; the MCP tools send no session, so no conversation turn is stored), so another
#     run repeats no write. At worst the question is answered twice by the model and the
#     engine, and the cut attempt leaves a trace record of its own if it got that far.
#     A new action is NOT replayed until it is added here on purpose.
#   * what is left of the call's budget (``options.timeoutMs``, else the transport timeout)
#     after the wait is at least ``_REPLAY_MIN_REMAINING_S``. Every further attempt gets only
#     that remainder, as its ``timeoutMs`` and as a limit on the wait here, so the call as a
#     whole takes no longer than one attempt was allowed.
# While that holds, an attempt that again meets "no microVM yet" (``_NOT_THERE_YET_STATUSES``,
# AgentCore's retryable conflict, or another response without an event) is followed by the
# next. Anything else it answers, an error of the CM included, is the answer.
_REPLAYABLE_ACTIONS = frozenset({None, "translate", "kbSearch", "graphTraverse"})
# What an attempt needs once the microVM is there: 3.0 to 3.9 s pass from a new
# microVM's first log line to the answer.
_REPLAY_MIN_REMAINING_S = 5.0
# Before the first further attempt, and between two of them. The first is short because an
# attempt may be held by AgentCore until the new microVM is ready, which is the quickest way
# to the answer; later ones leave AgentCore a moment between two refusals.
_REPLAY_PAUSE_S = 1.0
_REPLAY_BETWEEN_S = 2.0
# A bound besides the budget (the transport's is 120 s): refusals come back within 0.4 to 4 s.
_REPLAY_MAX_ATTEMPTS = 12
# AgentCore's own answer for "the runtime did not answer me": 424 (RuntimeClientError). After
# a cut any 424 is read as "no microVM yet": the cut is the evidence that the microVM is being
# replaced.
_NOT_THERE_YET_STATUSES = frozenset({424})
# On a FIRST attempt only the one form of it that says so itself. 424 is also what
# AgentCore answers when the CM's own code answered an HTTP error ("Received error (500) from
# runtime": the call ran) or when a runtime never became healthy; "(502) from runtime" is
# AgentCore having had no response from the container at all. A call that arrives just
# after the old microVM ended can be refused this way 5 to 7 s later instead of being cut,
# and the same call sent again is answered. The entry (``coa_entry.agentcore``) and Launchpad's
# turn sender (``services/agentcore/runtime.py``) read the same words the same way.
_NOT_READY_MARK = "(502) from runtime"
# What the caller reads instead of AgentCore's sentence when such a call is not sent again.
NOT_READY_MESSAGE = "Context Manager was starting and did not take the call."
# The end of every failure that is serve being restarted, or not answering in time. A tool
# error is read by the calling agent's model: without this it takes "no answer" for "no such
# data" and tells its user so. "Once" bounds what the model does with it.
RETRY_HINT = "This is temporary and says nothing about the data: call the tool again once with the same arguments."
# The same for a call that ran out of time on its own: it may be a cold start, or a question too wide.
TIMEOUT_HINT = (
    "This says nothing about the data: call the tool again once with the same arguments; "
    "if it is stopped again, ask a narrower question."
)

# Counters of one tool call, for its audit line. The layer that writes the line puts a dict
# here before the call; the client adds to it. A dict, not a value: the tool may run in a
# child task, whose own context would hide a value set there from the parent.
cm_call_notes: ContextVar[dict[str, int] | None] = ContextVar("cm_call_notes", default=None)
STREAM_RETRIES_NOTE = "cm_stream_retries"


def derive_runtime_session_id(user_id: str, *, mcp_session_id: str | None, namespace_id: str) -> str:
    """Derive the CM runtime session id for one tool call.

    Deterministic, so every call of one MCP session lands on the same warm CM
    microVM. Scoped by ``mcp_session_id`` when the caller resolved one, else by
    ``namespace_id``, so a session-less caller still reuses one microVM per
    namespace.

    ``user_id`` is ALWAYS part of the key: AgentCore treats a runtime session as
    the isolation boundary (one microVM per session) but does not bind sessions to
    users, so two callers must never share one. Hashing an injective JSON encoding
    of the parts keeps distinct (user, scope) pairs distinct, keeps the header
    within AgentCore's character set and length bounds whatever the inputs hold,
    and does not echo the MCP session id or user id onto another service's logs.
    """
    scope = ["mcp-session", mcp_session_id] if mcp_session_id else ["namespace", namespace_id]
    digest = hashlib.sha256(json.dumps([user_id, *scope]).encode()).hexdigest()
    # 8-char prefix + 64 hex chars = 72, inside AgentCore's 33..256 bounds (a shorter id is a 400).
    return f"{_RUNTIME_SESSION_ID_PREFIX}{digest}"


def _is_retryable_conflict(status_code: int, body: str) -> bool:
    """Whether a response is AgentCore's RetryableConflictException.

    It shares HTTP 409 with the non-retryable ConflictException; they differ only by
    message, so the body is inspected.
    """
    if status_code != 409:
        return False
    text = body.lower()
    return "retryableconflict" in text or "please retry" in text


class ContextManagerClient:
    """Async HTTP client for invoking the Context Manager via AgentCore."""

    def __init__(self, runtime_arn: str, region: str):
        """Initialize the client and build the AgentCore invocation URL."""
        encoded_arn = quote(runtime_arn, safe="")
        self._region = region
        self._url = f"{agentcore_data_plane_endpoint(region)}/runtimes/{encoded_arn}/invocations?qualifier=DEFAULT"
        # Fast connect timeout, long read budget (the CM does full tiered
        # resolution). No retry of a failure the CM reported or of a connection
        # that could not be made: the CM retries its own dependencies, so
        # retrying the whole invocation would stack retries across layers. The
        # two exceptions are in ``invoke``: a session conflict (the call never
        # reached the CM) and a response cut before its first event.
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(
                connect=2.0,
                read=_INVOKE_TIMEOUT_S,
                write=_INVOKE_TIMEOUT_S,
                pool=_INVOKE_TIMEOUT_S,
            )
        )
        logger.info(
            "cm_client_initialized",
            runtime_arn=runtime_arn,
            region=region,
        )

    async def invoke(self, payload: dict, bearer_token: str, *, runtime_session_id: str | None = None) -> dict:
        """Invoke the Context Manager with the given payload.

        The Context Manager's @app.entrypoint is an async generator. AgentCore
        returns responses as text/event-stream (SSE). We use httpx-sse to parse
        the stream per the SSE spec and return the first event's JSON payload.

        ``runtime_session_id`` (``derive_runtime_session_id``) routes the call to that AgentCore runtime
        session; ``None`` omits the header, so AgentCore starts a new session for this call. Raises
        ``ContextManagerError`` with the HTTP status, 504 on a timeout or 502 on a transport error.

        A response cut before its first event, and a call refused because the session had no microVM yet, are
        sent again while ``_replay_of`` allows it; ``payload`` itself is never changed. 503 when the session's
        new microVM did not answer within the call's time, or when such a call is not one that is sent again.
        """
        # IAM inbound: the Context Manager runtime authenticates this runtime's role; the user's token travels
        # in the forwarded header, where the Context Manager verifies it again.
        iam_inbound = inbound_auth_mode() == INBOUND_AUTH_IAM
        headers = {"Content-Type": "application/json"}
        if not iam_inbound:
            headers["Authorization"] = f"Bearer {bearer_token}"
        if runtime_session_id:
            headers[RUNTIME_SESSION_HEADER] = runtime_session_id
        started = time.monotonic()
        # What the first attempt met, for the lines about the wait: "cut" or "refused".
        met = "cut"
        try:
            return await self._invoke_through_conflicts(payload, bearer_token, headers, iam_inbound=iam_inbound)
        except _StreamCutError as cut:
            elapsed_s = time.monotonic() - started
            failure = ContextManagerError(502, str(cut))
            failure.__cause__ = cut
            first = _replay_of(payload, elapsed_s + _REPLAY_PAUSE_S)
            logger.warning(
                "cm_invoke_stream_cut",
                retry=first is not None,
                elapsed_ms=int(elapsed_s * 1000),
                **({} if first is None else {"remaining_ms": int(first[1] * 1000)}),
                detail=str(cut),
            )
            if first is None:
                if _reads_only(payload):
                    # Only the call's time is short: what happened is still serve being restarted.
                    failure = ContextManagerError(502, f"{cut}. {RETRY_HINT}")
                raise failure from cut
        except _NotReadyError as refused:
            # No microVM for the session yet, and no cut before it (see ``_NOT_READY_MARK``): the same wait.
            met = "refused"
            elapsed_s = time.monotonic() - started
            failure = refused
            first = _replay_of(payload, elapsed_s + _REPLAY_PAUSE_S)
            logger.warning(
                "cm_invoke_not_ready",
                retry=first is not None,
                elapsed_ms=int(elapsed_s * 1000),
                **({} if first is None else {"remaining_ms": int(first[1] * 1000)}),
                status=refused.status_code,
            )
            if first is None:
                # Not sent again (it may write, or the call's time is short). The caller reads this
                # sentence, not AgentCore's; only a call that reads is told to try again.
                hint = f" {RETRY_HINT}" if _reads_only(payload) else ""
                raise ContextManagerError(503, f"{NOT_READY_MESSAGE}{hint}") from refused
        notes = cm_call_notes.get()
        attempts = 0
        while True:
            pause_s = _REPLAY_PAUSE_S if attempts == 0 else _REPLAY_BETWEEN_S
            replay = _replay_of(payload, time.monotonic() - started + pause_s)
            if replay is None or attempts >= _REPLAY_MAX_ATTEMPTS:
                # The new microVM did not come within the call's time. What the last attempt met is in the log.
                logger.warning(
                    "cm_invoke_stream_cut_not_recovered", attempts=attempts, first=met, last=str(failure)[:200]
                )
                raise ContextManagerError(
                    503, f"Context Manager was restarting and did not answer within the call's time. {RETRY_HINT}"
                ) from failure
            replay_payload, remaining_s = replay
            await asyncio.sleep(pause_s)
            attempts += 1
            if notes is not None:
                notes[STREAM_RETRIES_NOTE] = notes.get(STREAM_RETRIES_NOTE, 0) + 1
            try:
                response = await asyncio.wait_for(
                    self._invoke_through_conflicts(replay_payload, bearer_token, headers, iam_inbound=iam_inbound),
                    timeout=remaining_s,
                )
            except _StreamCutError as cut:
                failure = ContextManagerError(502, str(cut))
                failure.__cause__ = cut
                logger.warning("cm_invoke_stream_cut_again", attempt=attempts, detail=str(cut))
                continue
            except ContextManagerError as error:
                if not _no_microvm_yet(error):
                    raise
                failure = error
                logger.warning("cm_invoke_replay_refused", attempt=attempts, status=error.status_code)
                continue
            except TimeoutError as exc:
                logger.error("cm_invoke_retry_timeout", attempt=attempts, remaining_ms=int(remaining_s * 1000))
                raise ContextManagerError(
                    504,
                    f"Context Manager request timed out (sent again after an interrupted response). {RETRY_HINT}",
                ) from exc
            logger.info(
                "cm_invoke_stream_cut_recovered",
                attempts=attempts,
                first=met,
                total_ms=int((time.monotonic() - started) * 1000),
            )
            return response

    async def _invoke_through_conflicts(
        self, payload: dict, bearer_token: str, headers: dict[str, str], *, iam_inbound: bool
    ) -> dict:
        """One invocation, waiting out AgentCore's session conflicts (409); raises ``_StreamCutError`` on a cut."""
        # One attempt per delay, plus a final attempt after the last delay (None: no retry left).
        for delay_s in (*_CONFLICT_RETRY_DELAYS_S, None):
            try:
                if iam_inbound:
                    # Signed per attempt: a signature is bound to its timestamp.
                    return await self._invoke_once_signed(payload, bearer_token, headers)
                return await self._invoke_once(payload, headers)
            except _RetryableConflictError as exc:
                if delay_s is None:
                    logger.warning("cm_invoke_session_conflict_exhausted", attempts=len(_CONFLICT_RETRY_DELAYS_S) + 1)
                    raise ContextManagerError(409, str(exc)) from exc
                logger.info("cm_invoke_session_conflict_retry", delay_s=delay_s)
                await asyncio.sleep(delay_s)
        raise AssertionError("unreachable: the final attempt returns or raises")

    async def _invoke_once_signed(self, payload: dict, user_token: str, headers: dict[str, str]) -> dict:
        """One SigV4-signed attempt (IAM inbound). The exact bytes that are signed are the bytes sent."""
        body = json.dumps(payload).encode("utf-8")
        try:
            credentials = await asyncio.to_thread(current_credentials)
        except Exception as exc:
            logger.error("cm_invoke_no_credentials", error=str(exc))
            raise ContextManagerError(502, "Cannot sign the Context Manager invocation") from exc
        signed = signed_invocation_headers(
            url=self._url,
            body=body,
            token=user_token,
            region=self._region,
            extra_headers={name: value for name, value in headers.items() if name != "Content-Type"},
            credentials=credentials,
        )
        return await self._invoke_once(None, signed, content=body)

    async def _invoke_once(
        self, payload: dict | None, headers: dict[str, str], *, content: bytes | None = None
    ) -> dict:
        """One invocation attempt; raises ``_RetryableConflictError`` on a session conflict.

        ``content`` (pre-serialized, signed body) replaces ``payload`` for a signed attempt. Raises
        ``_StreamCutError`` when the response started and ended, cleanly or not, before its first event.
        """
        body_kwargs: dict = {"content": content} if content is not None else {"json": payload}
        streaming = False
        try:
            async with aconnect_sse(self._client, "POST", self._url, headers=headers, **body_kwargs) as event_source:
                status_code = event_source.response.status_code
                if status_code >= 400:
                    # Lenient decode: a non-UTF-8 error body (e.g. from a proxy) must not mask the HTTP status.
                    full_body = (await event_source.response.aread()).decode(errors="replace")
                    body = full_body[:200]
                    if _is_retryable_conflict(status_code, full_body):
                        raise _RetryableConflictError(f"Context Manager returned 409: {body}")
                    logger.warning("cm_invoke_error", status=status_code, body=body)
                    if status_code in _NOT_THERE_YET_STATUSES and _NOT_READY_MARK in full_body:
                        raise _NotReadyError(status_code, f"Context Manager returned {status_code}: {body}")
                    raise ContextManagerError(status_code, f"Context Manager returned {status_code}: {body}")

                streaming = True
                async for sse in event_source.aiter_sse():
                    return sse.json()

                raise _StreamCutError("Context Manager returned empty SSE stream")

        except httpx.TimeoutException as exc:
            logger.error("cm_invoke_timeout", timeout_s=_INVOKE_TIMEOUT_S)
            raise ContextManagerError(
                504, f"Context Manager request timed out ({_INVOKE_TIMEOUT_S}s). {TIMEOUT_HINT}"
            ) from exc
        except (httpx.RemoteProtocolError, httpx.ReadError) as exc:
            if streaming:
                # The same cut, seen as a body that broke off instead of one that ended.
                raise _StreamCutError(f"Context Manager response broke off before its first event: {exc}") from exc
            logger.error("cm_invoke_http_error", error=str(exc))
            raise ContextManagerError(502, f"HTTP error invoking Context Manager: {exc}") from exc
        except httpx.HTTPError as exc:
            logger.error("cm_invoke_http_error", error=str(exc))
            raise ContextManagerError(502, f"HTTP error invoking Context Manager: {exc}") from exc

    async def close(self) -> None:
        """Close the underlying HTTP client, releasing pooled connections."""
        await self._client.aclose()


class ContextManagerError(Exception):
    """Raised when a Context Manager invocation fails, at any layer.

    One type for transport failures (raised here) and CM-signalled errors (raised
    by ``tools.execution`` from a ``statusCode >= 400`` in the response), so the
    tool layer maps every CM failure to the same ``CM <code>: <message>`` error.
    ``status_code`` is the HTTP status when AgentCore/the CM returned one;
    otherwise the gateway-style code for the failure: 504 for a timeout, 502 for
    a transport error or an empty response stream.
    """

    def __init__(self, status_code: int, message: str) -> None:
        """Record ``status_code`` alongside the human-readable ``message``."""
        super().__init__(message)
        self.status_code = status_code
        self.message = message


class ContextManagerDeniedError(ContextManagerError):
    """The Context Manager's own response carries ``statusCode`` 403.

    Raised by ``tools.execution`` only, from the Context Manager's response. There 403
    usually means its authorization layer said no (namespace admission, a metric the
    grant does not include, the SQL firewall - which also fails closed on a generated
    query it cannot attribute to stored tables). It ALSO means the Context Manager could
    not decide: its policies were unavailable or their evaluation raised. It sends the
    same status and the same "Access denied" for both, so this type cannot tell an
    outage of its authorization from a refusal. It is never raised for an HTTP 403 of the
    invocation itself, which is AgentCore refusing this runtime and stays a plain
    ``ContextManagerError``. Every ``except ContextManagerError`` still catches it and
    the status and message are unchanged; the type is for whoever counts refusals apart
    from failures. ``reason`` is a fixed code.
    """

    reason = "cm_denied"


class _NotReadyError(ContextManagerError):
    """AgentCore had no microVM to give the call to: 424 "Received error (502) from runtime" (``_NOT_READY_MARK``).

    A ``ContextManagerError`` with that status for everything that does not look at the type: after a cut it
    is one of the refusals that are waited out, as any 424 is there.
    """


class _RetryableConflictError(Exception):
    """AgentCore is provisioning or tearing down the runtime session; retry shortly."""


class _StreamCutError(Exception):
    """A 2xx response ended, or broke off, before its first event (see ``_REPLAYABLE_ACTIONS``)."""


def _no_microvm_yet(error: ContextManagerError) -> bool:
    """Whether what a further attempt met is AgentCore not having the session's new microVM yet."""
    return error.status_code in _NOT_THERE_YET_STATUSES or isinstance(error.__cause__, _RetryableConflictError)


def _reads_only(payload: dict) -> bool:
    """Whether ``payload`` is one of the calls that may be sent again (see ``_REPLAYABLE_ACTIONS``)."""
    return payload.get("action") in _REPLAYABLE_ACTIONS and not payload.get("stream")


def _replay_of(payload: dict, used_s: float) -> tuple[dict, float] | None:
    """The payload and the time limit of a further attempt after a cut one, or ``None`` when there is to be none.

    ``used_s`` is what the call will have used when the attempt starts. The copy differs from ``payload``
    only in ``options.timeoutMs``, and only when the caller set one: it becomes what is left of it.
    """
    if not _reads_only(payload):
        return None
    options = payload.get("options")
    # The checks stand on the branches that use the two values, so the type checker narrows them there.
    if isinstance(options, dict):
        timeout_ms = options.get("timeoutMs")
        if isinstance(timeout_ms, int) and not isinstance(timeout_ms, bool) and timeout_ms > 0:
            remaining_s = timeout_ms / 1000 - used_s
            if remaining_s < _REPLAY_MIN_REMAINING_S:
                return None
            return {**payload, "options": {**options, "timeoutMs": int(remaining_s * 1000)}}, remaining_s
    remaining_s = float(_INVOKE_TIMEOUT_S) - used_s
    if remaining_s < _REPLAY_MIN_REMAINING_S:
        return None
    return payload, remaining_s
