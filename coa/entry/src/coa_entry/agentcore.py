"""``/agentcore/serve/`` and ``/agentcore/mcp/``: verify the user, then call the runtime with SigV4.

The browser and MCP clients cannot sign AWS requests, and with a self-signed identity provider AgentCore cannot
validate their tokens itself. The entry therefore checks the token, invokes the runtime with its own role and hands
the token to the runtime in a custom header, where it is verified again. A valid token is required before any
AWS call is made.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import re
from collections.abc import AsyncGenerator, Callable, Mapping, MutableMapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import aiohttp
from aiohttp import web
from multidict import CIMultiDict
from yarl import URL

from . import FORWARDED_TOKEN_HEADER
from .backends import MCP_RUNTIME_ARN, SERVE_RUNTIME_ARN, BackendRegistry
from .config import EntryConfig
from .proxying import (
    STATE_KEY,
    BodyBudget,
    BodyLimits,
    BodyTimeoutError,
    BodyTooLargeError,
    BudgetExhaustedError,
    ShareExhaustedError,
    body_timeout_response,
    busy_response,
    caller_busy_response,
    declared_length,
    json_error,
    note,
    read_body,
    read_up_to,
    relay,
)
from .server import mark_authenticated
from .sigv4 import CredentialSource, sign_request
from .tokens import (
    ConfirmationUnavailableError,
    KeysUnavailableError,
    TokenError,
    TokenVerifier,
    UserGate,
    bearer_token,
    require_address,
)

logger = logging.getLogger(__name__)

RUNTIME_SESSION_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id"
MCP_SESSION_HEADER = "Mcp-Session-Id"
MCP_PROTOCOL_VERSION_HEADER = "Mcp-Protocol-Version"

# Session identifiers are opaque to the entry; this only keeps header injection and oversized values out.
_SESSION_VALUE_RE = re.compile(r"^[\x21-\x7e]{1,256}$")
_PASSED_REQUEST_HEADERS = (RUNTIME_SESSION_HEADER, MCP_SESSION_HEADER, MCP_PROTOCOL_VERSION_HEADER)
_PASSED_RESPONSE_HEADERS = (
    "Content-Type",
    RUNTIME_SESSION_HEADER,
    MCP_SESSION_HEADER,
    MCP_PROTOCOL_VERSION_HEADER,
    "x-amzn-RequestId",
)
_UNAUTHORIZED = {"WWW-Authenticate": 'Bearer error="invalid_token"'}

# AgentCore's retryable conflict. One error and no other is sent again by the entry.
#
# What it is, from AWS: the service model of bedrock-agentcore (2024-02-28) gives InvokeAgentRuntime the error
# RetryableConflictException, HTTP 409, modelled ``retryable: {throttling: false}`` - which makes every AWS
# SDK in its standard retry mode send the call again. The developer guide ("Invoke an AgentCore Runtime
# agent", Error handling) says: "Occurs (HTTP 409) when a second operation targets a session while the
# service is provisioning or tearing down that session. The message is `Session operation in progress,
# please retry`. This condition is transient and retryable. The window is brief and already-running sessions
# are not affected. Retry with short exponential backoff. The AWS SDKs auto-retry this exception when default
# retries are enabled. If you disabled retries or call the API directly, retry it yourself."
#
# In a stock deployment the browser calls AgentCore through such an SDK. Here the entry makes the call, by
# hand, so the retry is the entry's to do; without it the first question after a few idle minutes fails.
#
# The limit of that evidence: AWS does not say in so many words that the refused invocation did not start.
# It is implied - the call is refused because the session cannot take an operation, the answer is an error
# and not the runtime's stream, and AWS has every SDK repeat it - and the entry relies on that, as the SDKs do.
#
# Bounds: at most ``agentcore_conflict_retries`` further attempts (4), waiting 0.2, 0.4, 0.8, 1.6 s, each
# 20 % more or less at random, and none begun that would end later than 5 s after the first attempt. Only this
# error: no other status, no other 409, no time-out, no failed connection. Only before anything has been
# relayed: an error answer has sent the client nothing; an answer that has begun is never repeated.
RETRYABLE_CONFLICT = "RetryableConflictException"
_CONFLICT_RETRY_BASE_SECONDS = 0.2
_CONFLICT_RETRY_JITTER = 0.2
_CONFLICT_RETRY_CAP_SECONDS = 5.0
_SAFE_ERROR_TYPE_RE = re.compile(r"[A-Za-z]{1,64}")

# An answer that ends before its first byte.
#
# What it is: AgentCore ends a session's environment (microVM) when the session has been idle for the runtime's
# idle time (900 s here) and when it reaches its maximum lifetime. Measured: the environment is ended about
# 912 s after the session's last activity, and a request that arrives from about 907 s on is still given to
# it. If it has not been answered by then, the invocation's answer - 200, ``text/event-stream``, already
# begun - simply ends, with nothing in it. Passed on as it came, that is a complete-looking answer of zero
# bytes.
#
# Nobody behind the entry can repair it. On the MCP route the MCP runtime does send its own call to the question
# service again when that one is cut, but a person's MCP session and the question-service session it uses are
# always last used at the same moment, so the two environments are ended together: the one that would send
# again is gone 0.4 s after it noticed. On the question-service route there is nobody in
# between at all.
#
# So the entry does one of two things, and never passes the empty answer on:
#
# * The request only reads (``sent_again_after_a_cut``): it is sent again, signed anew with the same body,
#   token header and session headers, and the answer that comes is written into the answer the client is
#   already reading. The client has received nothing so far, so it cannot get an answer twice. What may happen
#   twice is the work. Nothing is counted per call on either route (the only call counters are the dedicated
#   MCP service's, taken once per tool call, and it is not behind the entry), and none of these requests
#   stores a conversation turn. For the actions and the MCP methods below the work leaves nothing behind. For
#   a question (the MCP tool ``query``, a question to the question service that is not a stream) it can leave
#   one more record in the query history, if the attempt that was cut wrote one: the question service writes a
#   query's record when the query has ended, or when it sees its caller go away. An environment that is
#   ended in the middle of a query has been observed to stop at once - no record written, no line about a
#   caller going away - but AWS documents nowhere that an environment is always ended like that.
# * Any other request, an attempt that fails in another way, the time running out, or
#   ``ENTRY_AGENTCORE_CUT_RESEND_SECONDS=0``: the stream gets one message in its own format saying that the
#   answer was interrupted and to ask again (``interrupted_farewell``). The Playground shows it with its Retry
#   button; an MCP client's tool call fails with that sentence.
#
# A question asked as a stream (the Playground's) is of the second kind, on purpose. "At most one more
# record" cannot be ruled out for it either, it belongs to a conversation its user is looking at - where a
# second record of a question asked once would be seen - and the Playground has a Retry button for exactly
# this message. So the person decides whether the question is asked again, not the entry.
#
# How long it takes, measured: the session's new environment answered 7 to 19 s after the old one had ended.
# A call sent in between was held by AgentCore until then (the MCP runtime's 8 to 16 s, the question service's
# 9 to 15 s), or was answered 424 "Received error (502) from runtime" after 4 s, or got the empty answer again
# within 0.4 s. No 409 was seen, but that is what AWS documents for a session being torn down. So the first
# further attempt goes out after a short pause - when it is held, that is the quickest way to the answer - and
# an attempt that meets one of those three is followed by the next after a longer one, for as long as
# ``agentcore_cut_resend_seconds`` (30 s) from the cut. An attempt that is under way is never cut short by
# that: it has the connect timeout and the silence limit of any invocation (780 s by default) and no total.
_CUT_RESEND_PAUSE_SECONDS = 1.0
_CUT_RESEND_BETWEEN_SECONDS = 2.0
# AgentCore's "the runtime did not answer me" (RuntimeClientError). After a cut, and during any wait for a new
# environment, every 424 is read as "no environment yet".
_NO_RUNTIME_YET_STATUS = 424

# A request that is refused because the environment is not there.
#
# Two more facts about AgentCore that the above does not cover:
#
# * How AgentCore says it for a runtime of the MCP protocol. Its own errors come as JSON-RPC errors in an HTTP
#   200 that is not an event stream (protocol versions up to 2025-11-25; AWS, "MCP protocol contract", Error
#   handling): -32010 for RuntimeClientError - the 424 - and -32005 for the conflicts, the retryable one with
#   the message "Session operation in progress, please retry". So an answer of a further attempt that is
#   not an event stream can still be "no environment yet": taken for another failure, it would end the
#   attempts seconds before the new environment comes.
# * A request that arrives just after the old environment has ended is not cut at all. It is refused, 5 to 7 s
#   later, as its FIRST answer: 424 "Received error (502) from runtime" (for the MCP runtime the JSON-RPC
#   form). Passed on, the client would get that 424 - or, on the MCP route, AgentCore's own sentence in a 200.
#
# So "no environment yet" is one question (``_no_environment_yet``), asked of every answer:
#
# * while the entry is waiting for a new environment - after a cut, or after a first refusal: 424, the
#   retryable conflict, and on the MCP route the JSON-RPC errors -32010 and -32005 "please retry";
# * of a first answer, before anything suggests the environment is being replaced: only the refusal that says
#   so itself, the one whose text has "(502) from runtime" - AgentCore had no response from the container.
#   RuntimeClientError is also what a runtime's own HTTP error becomes ("Received error (500) from runtime":
#   the request ran) and what a runtime that never became healthy gets; those are failures and stay so.
#
# A first refusal is then treated as the cut is, with the same list, the same pauses and the same time
# (``agentcore_cut_resend_seconds`` from the refusal): a request that only reads is sent again until the new
# environment answers - nothing has been sent to the client, so the answer that comes is relayed as any first
# answer is - and any other request, or the time running out, gets one message in the stream's own format
# (``starting_farewell``): the service is starting, ask again. Nothing AgentCore wrote is passed on.
_NOT_READY_MARK = b"(502) from runtime"
_JSONRPC_RUNTIME_CLIENT_ERROR = -32010
_JSONRPC_CONFLICT = -32005
# How much of an answer is read to tell: AgentCore's refusals are a few hundred bytes.
_LOOK_BYTES = 2047
# The six tools of the MCP runtime behind the entry; all of them read. A tool is NOT sent again until it is
# added here on purpose (tests/test_agentcore_cut.py compares this with the MCP server's own list).
REPLAYED_MCP_TOOLS = frozenset(
    {"list_metrics", "describe_schema", "query", "translate_sparql", "rag_retrieval", "graph_traversal"}
)
_REPLAYED_MCP_METHODS = frozenset({"initialize", "ping", "tools/list"})
# Actions of the question service that write nothing. ``createSession`` and ``deleteSession`` are not here.
REPLAYED_SERVE_ACTIONS = frozenset(
    {
        "getRecentSession",
        "getSessionHistory",
        "listSessions",
        "listQueryTraces",
        "getQueryTrace",
        "translate",
        "kbSearch",
        "graphTraverse",
    }
)
INTERRUPTED_MESSAGE = "The answer was interrupted before it finished. Ask again."
# What a client reads when AgentCore had no environment for the session and the entry does not, or no longer,
# send the request again (see "A request that is refused because the environment is not there").
STARTING_MESSAGE = "The service is starting. Ask again in a moment."


class AgentCoreProxy:
    """Handler for the two AgentCore prefixes."""

    def __init__(
        self,
        *,
        config: EntryConfig,
        registry: BackendRegistry,
        verifier: TokenVerifier | None,
        credentials: Callable[[], CredentialSource],
        endpoint: str,
        session: aiohttp.ClientSession,
        user_gate: UserGate | None = None,
    ) -> None:
        """Create the handler.

        ``verifier`` admits callers of the MCP endpoint (a person's own MCP client), ``user_gate`` callers of
        the question service (the Launchpad console's host, for the signed-in user). Either is ``None`` when
        it is not configured; its route then answers 503.
        """
        self._config = config
        self._registry = registry
        self._verifier = verifier
        self._user_gate = user_gate
        self._credentials = credentials
        self._endpoint = endpoint
        self._session = session
        # Request-body bytes set aside for questions and MCP calls in flight, both runtimes together.
        self.body_budget = BodyBudget(
            "agentcore",
            config.agentcore_body_budget_bytes,
            user_share_bytes=config.agentcore_body_user_share_bytes,
            address_share_bytes=config.agentcore_body_address_share_bytes,
            shared_addresses=frozenset(config.shared_addresses),
        )

    async def handle(self, request: web.Request, *, mcp: bool) -> web.StreamResponse:
        """Invoke the serve runtime (``mcp=False``) or the MCP runtime for one client request."""
        if request.method != "POST":
            # AgentCore offers InvokeAgentRuntime (POST) only; MCP clients treat 405 on GET as "no server stream".
            return json_error(405, "Only POST is supported on this path.", headers={"Allow": "POST"})
        if (self._verifier if mcp else self._user_gate) is None:
            note(
                request,
                backend_missing="token verification "
                + ("(ENTRY_OIDC_MCP_AUDIENCES)" if mcp else "(ENTRY_OIDC_CONSOLE_AUDIENCE)"),
            )
            return json_error(503, "This service is not available yet.")

        # The caller is authenticated before anything about the deployment is said or read. The two routes
        # take different tokens and neither takes the other's: a person's MCP client presents its own ID
        # token; the question service is reached through the console's host, with the user's console token.
        authorization = request.headers.get("Authorization")
        try:
            token = bearer_token(authorization)
            if mcp:
                assert self._verifier is not None  # noqa: S101
                claims = await self._verifier.verify(token)
                # A person's MCP client: the same person the console would see, so the same requirement.
                # (The console's gate applies it itself.)
                require_address(claims)
            else:
                assert self._user_gate is not None  # noqa: S101
                claims = await self._user_gate.admit(authorization, request.remote or "")
        except TokenError as exc:
            note(request, auth_failure=exc.reason)
            return json_error(401, "A valid token is required.", headers=_UNAUTHORIZED)
        except KeysUnavailableError:
            note(request, auth_failure="keys unavailable")
            return json_error(503, "The identity provider's signing keys are not reachable from the entry.")
        except ConfirmationUnavailableError:
            note(request, auth_failure="confirmation unavailable")
            return json_error(503, "The identity provider could not be asked whether the token is still valid.")
        note(request, user=str(claims["sub"]))
        # From here on the connection belongs to a verified user: the listener neither evicts it at a cap nor
        # applies the send deadline (an answer may be silent, or unread, for minutes).
        mark_authenticated(request)

        backends = self._registry.current
        runtime_arn = backends.mcp_runtime_arn if mcp else backends.serve_runtime_arn
        if runtime_arn is None:
            leaf = MCP_RUNTIME_ARN if mcp else SERVE_RUNTIME_ARN
            note(request, backend_missing=self._registry.parameter_name(leaf))
            return json_error(503, "This runtime is not available yet: it has not been registered with the entry.")

        # The body is held from here until the answer has ended (what is written into a stream that falls silent
        # depends on it). A verified user's connection is never closed to make room, so the connection caps do
        # not bound what these bodies take together: one budget does. A request sets aside its declared length,
        # or the whole per-request limit while a chunked body of unknown length arrives. One user, and one
        # address, can set aside only a share of the budget, so one caller cannot make the others wait.
        length = declared_length(request)
        if length is not None and length > self._config.max_agentcore_body_bytes:
            return json_error(413, "Request body too large.")
        reserved = length if length is not None else self._config.max_agentcore_body_bytes
        try:
            hold = self.body_budget.take(reserved, user=str(claims["sub"]), address=request.remote or "")
        except ShareExhaustedError:
            return caller_busy_response(request)
        except BudgetExhaustedError:
            return busy_response(request, "The service is busy. Try again shortly.")
        try:
            try:
                body = await read_body(
                    request,
                    BodyLimits(
                        max_bytes=self._config.max_agentcore_body_bytes,
                        idle_seconds=self._config.body_idle_timeout_seconds,
                        total_seconds=self._config.body_timeout_seconds,
                        min_bytes_per_second=self._config.body_min_bytes_per_second,
                        rate_grace_seconds=self._config.body_rate_grace_seconds,
                    ),
                )
            except BodyTooLargeError:
                return json_error(413, "Request body too large.")
            except BodyTimeoutError:
                return body_timeout_response(request)
            # A chunked body turned out smaller than the limit: only what is held stays set aside.
            hold.shrink_to(len(body))
            return await self._invoke(request, runtime_arn, token, body, mcp=mcp)
        finally:
            hold.release()

    async def _invoke(
        self, request: web.Request, runtime_arn: str, token: str, body: bytes, *, mcp: bool
    ) -> web.StreamResponse:
        """Sign and send the invocation, and relay its answer."""
        headers: dict[str, str] = {
            "Content-Type": request.headers.get("Content-Type", "application/json"),
            "Accept": request.headers.get("Accept", "application/json, text/event-stream"),
            "Accept-Encoding": "identity",
            # Set by the entry only, after verification. A copy sent by the client never reaches this point:
            # headers are built from scratch here rather than copied from the request.
            FORWARDED_TOKEN_HEADER: token,
        }
        for name in _PASSED_REQUEST_HEADERS:
            value = request.headers.get(name)
            if value is None:
                continue
            if not _SESSION_VALUE_RE.fullmatch(value):
                return json_error(400, f"Invalid {name} header.")
            headers[name] = value

        url = f"{self._endpoint}/runtimes/{quote(runtime_arn, safe='')}/invocations?qualifier=DEFAULT"
        loop = asyncio.get_running_loop()
        source = self._credentials()
        frozen = await loop.run_in_executor(None, source.get_frozen_credentials)
        timeout = aiohttp.ClientTimeout(
            total=None,
            connect=self._config.agentcore_connect_timeout_seconds,
            sock_read=self._config.agentcore_idle_timeout_seconds,
        )
        began = loop.time()
        retries = 0
        # The wait for a new environment (see "A request that is refused because the environment is not there"):
        # when the first refusal came, whether this request is one that is sent again, and how often it was.
        refused_at: float | None = None
        resend = False
        resends = 0
        fields = {
            "request_id": request.get(STATE_KEY, {}).get("request_id", ""),
            "runtime": "mcp" if mcp else "serve",
        }
        while True:
            # Signed anew for every attempt (the signature carries the time); body, token header and session
            # headers are the same.
            signed = sign_request(
                method="POST", url=url, headers=headers, body=body, credentials=frozen, region=self._config.region
            )
            try:
                # encoded=True: the ARN's %3A / %2F must reach AgentCore exactly as signed.
                async with self._session.post(
                    URL(url, encoded=True), data=body, headers=signed, timeout=timeout, allow_redirects=False
                ) as upstream:
                    request_id = upstream.headers.get("x-amzn-RequestId", "")
                    if refused_at is None:
                        note(request, upstream_status=upstream.status, upstream_request_id=request_id)
                    else:
                        note(request, resend_status=upstream.status, resend_request_id=request_id)
                    # During the wait for a new environment the conflict is one of the things waited out.
                    wait = None
                    if refused_at is None:
                        wait = self._conflict_wait(upstream, retries, loop.time() - began)
                    if wait is None:
                        not_yet, read = await _no_environment_yet(upstream, mcp=mcp, waiting=refused_at is not None)
                        if not not_yet:
                            if refused_at is not None and 200 <= upstream.status < 300:
                                logger.info(
                                    "agentcore_runtime_not_ready_recovered",
                                    extra={"fields": {**fields, "attempts": resends}},
                                )
                            again = _Invocation(
                                url=url, headers=headers, body=body, credentials=frozen, timeout=timeout
                            )
                            return await self._respond(request, upstream, body, mcp=mcp, again=again, read=read)
                    status = upstream.status
            except TimeoutError:
                return json_error(504, "The runtime did not answer in time.")
            except aiohttp.ClientError as exc:
                note(request, upstream_error=type(exc).__name__)
                return json_error(502, "The runtime could not be reached.")
            if wait is not None:
                # The retryable conflict, and room for another attempt: nothing has been sent to the client.
                retries += 1
                note(request, agentcore_retries=retries)
                logger.info(
                    "agentcore_call_retried",
                    extra={
                        "fields": {
                            **fields,
                            "attempt": retries,
                            "wait_ms": round(wait * 1000),
                            "status": status,
                            "error_type": RETRYABLE_CONFLICT,
                        }
                    },
                )
                await asyncio.sleep(wait)
                continue
            # No environment for the session yet, and nothing has been sent to the client.
            if refused_at is None:
                refused_at = loop.time()
                resend = self._config.agentcore_cut_resend_seconds > 0 and sent_again_after_a_cut(
                    mcp=mcp, request_body=body
                )
                logger.warning("agentcore_runtime_not_ready", extra={"fields": {**fields, "sent_again": resend}})
            pause = _CUT_RESEND_PAUSE_SECONDS if resends == 0 else _CUT_RESEND_BETWEEN_SECONDS
            if not resend or loop.time() - refused_at + pause > self._config.agentcore_cut_resend_seconds:
                return self._starting(request, body, mcp=mcp)
            await asyncio.sleep(pause)
            resends += 1
            note(request, agentcore_resends=resends)

    def _starting(self, request: web.Request, request_body: bytes, *, mcp: bool) -> web.Response:
        """Answer a request AgentCore had no environment for, when it is not sent again or the time for that is up.

        One message in the format of the stream the request asked for, as for an interrupted answer.
        """
        note(request, stream_ended_by="runtime not ready")
        farewell = starting_farewell(mcp=mcp, request_body=request_body)
        if farewell is None:
            return json_error(503, STARTING_MESSAGE)
        return web.Response(
            body=farewell,
            headers={"Content-Type": "text/event-stream", "Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    def _conflict_wait(self, upstream: aiohttp.ClientResponse, retries: int, elapsed: float) -> float | None:
        """How long to wait before sending the invocation again, or ``None`` if this answer is the answer.

        A wait is returned only for AgentCore's retryable conflict (see the comment at ``RETRYABLE_CONFLICT``),
        only while attempts are left, and only if the wait fits inside the cap counted from the first attempt.
        """
        if upstream.status != 409 or retries >= self._config.agentcore_conflict_retries:
            return None
        if upstream.headers.get("x-amzn-ErrorType", "").split(":", 1)[0] != RETRYABLE_CONFLICT:
            return None
        wait = _CONFLICT_RETRY_BASE_SECONDS * 2**retries
        wait *= 1 + random.uniform(-_CONFLICT_RETRY_JITTER, _CONFLICT_RETRY_JITTER)  # noqa: S311 - not a secret
        if elapsed + wait > _CONFLICT_RETRY_CAP_SECONDS:
            return None
        return wait

    async def _respond(
        self,
        request: web.Request,
        upstream: aiohttp.ClientResponse,
        request_body: bytes,
        *,
        mcp: bool,
        again: _Invocation,
        read: bytes | None = None,
    ) -> web.StreamResponse:
        """Relay ``upstream`` as the answer. ``read``: what ``_no_environment_yet`` has already read of its body."""
        if not 200 <= upstream.status < 300:
            # Nothing of a failed call's body is passed on. An error raised by the AgentCore service can name the
            # entry's role and account, with or without the AWS error-type header, and a failing runtime's body
            # is no better known. The client gets the status, the AWS error name when there is one, and the ids
            # to quote; the body goes to the entry's log. 401/403 mean the entry's own signature or permissions
            # were refused, which is not the caller's authentication failing (their token was verified above).
            error_type = upstream.headers.get("x-amzn-ErrorType", "").split(":", 1)[0]
            if read is None:
                read = await read_up_to(upstream.content, _LOOK_BYTES)
            detail = read.decode("utf-8", errors="replace")
            logger.warning(
                "agentcore_call_failed",
                extra={"fields": {"status": upstream.status, "error_type": error_type, "detail": detail}},
            )
            status = 502 if upstream.status in (401, 403) or upstream.status < 400 else upstream.status
            response = (
                json_error(status, "The runtime call failed.", errorType=error_type)
                if _SAFE_ERROR_TYPE_RE.fullmatch(error_type)
                else json_error(status, "The runtime call failed.")
            )
            _copy(upstream.headers, response.headers, (RUNTIME_SESSION_HEADER, MCP_SESSION_HEADER, "x-amzn-RequestId"))
            return response

        headers: CIMultiDict[str] = CIMultiDict()
        _copy(upstream.headers, headers, _PASSED_RESPONSE_HEADERS)
        headers["Cache-Control"] = "no-store"
        headers["X-Accel-Buffering"] = "no"
        seconds = self._config.agentcore_idle_timeout_seconds
        content_type = upstream.headers.get("Content-Type", "")
        # An event stream that says nothing is not an answer (see "An answer that ends before its first byte").
        # Any other kind of answer may be empty: a notification is answered 202 without a body.
        streams = upstream.status == 200 and _is_event_stream(content_type)
        return await relay(
            request,
            upstream,
            headers,
            on_silence=lambda: silence_farewell(
                mcp=mcp, request_body=request_body, content_type=content_type, seconds=seconds
            ),
            instead_of_nothing=(lambda: self._instead_of_no_answer(request, again, mcp=mcp)) if streams else None,
            prefix=read or b"",
        )

    async def _instead_of_no_answer(
        self, request: web.Request, invocation: _Invocation, *, mcp: bool
    ) -> AsyncGenerator[bytes]:
        """What the client gets when the runtime's answer ended before its first byte.

        The answer of a second attempt when the request is one that is sent again; otherwise, or when that
        attempt does not answer either, one error message in the stream's format. Nothing at all only for a
        request that has no such message (an MCP notification or batch): the caller then cuts the connection.
        """
        fields = {
            "request_id": request.get(STATE_KEY, {}).get("request_id", ""),
            "runtime": "mcp" if mcp else "serve",
        }
        resend = self._config.agentcore_cut_resend_seconds > 0 and sent_again_after_a_cut(
            mcp=mcp, request_body=invocation.body
        )
        logger.warning("agentcore_answer_cut", extra={"fields": {**fields, "sent_again": resend}})
        if resend:
            answered = False
            async with contextlib.aclosing(self._later_answer(request, invocation, mcp=mcp)) as chunks:
                async for chunk in chunks:
                    answered = True
                    yield chunk
            if answered:
                attempts = request.get(STATE_KEY, {}).get("agentcore_resends", 0)
                logger.info("agentcore_answer_cut_recovered", extra={"fields": {**fields, "attempts": attempts}})
                return
        farewell = interrupted_farewell(mcp=mcp, request_body=invocation.body)
        if farewell is not None:
            note(request, stream_ended_by="interrupted answer")
            yield farewell

    async def _later_answer(self, request: web.Request, invocation: _Invocation, *, mcp: bool) -> AsyncGenerator[bytes]:
        """The body of the same invocation, sent again until the session's new environment answers.

        An attempt that meets "no environment yet" - 424, the retryable conflict, for the MCP runtime their
        JSON-RPC forms (``_no_environment_yet``), or again an answer that ends before its first byte - is
        followed by the next, as long as that starts within ``agentcore_cut_resend_seconds`` of the cut.
        Anything else ends the attempts and yields nothing: another status, any other answer that is not an
        event stream, a connection that fails or stays silent. Once a byte has been yielded a failure is
        raised, as it is in the middle of any answer.
        """
        loop = asyncio.get_running_loop()
        began = loop.time()
        attempts = 0
        while True:
            pause = _CUT_RESEND_PAUSE_SECONDS if attempts == 0 else _CUT_RESEND_BETWEEN_SECONDS
            if loop.time() - began + pause > self._config.agentcore_cut_resend_seconds:
                return
            await asyncio.sleep(pause)
            attempts += 1
            note(request, agentcore_resends=attempts)
            signed = sign_request(
                method="POST",
                url=invocation.url,
                headers=invocation.headers,
                body=invocation.body,
                credentials=invocation.credentials,
                region=self._config.region,
            )
            begun = False
            try:
                async with self._session.post(
                    URL(invocation.url, encoded=True),
                    data=invocation.body,
                    headers=signed,
                    timeout=invocation.timeout,
                    allow_redirects=False,
                ) as upstream:
                    note(
                        request,
                        resend_status=upstream.status,
                        resend_request_id=upstream.headers.get("x-amzn-RequestId", ""),
                    )
                    error_type = upstream.headers.get("x-amzn-ErrorType", "").split(":", 1)[0]
                    not_yet, read = await _no_environment_yet(upstream, mcp=mcp, waiting=True)
                    if not not_yet:
                        if upstream.status != 200 or not _is_event_stream(upstream.headers.get("Content-Type", "")):
                            # As for a first attempt that fails: the body goes to the log, never to the client.
                            if read is None:
                                read = await read_up_to(upstream.content, _LOOK_BYTES)
                            detail = read.decode("utf-8", errors="replace")
                            logger.warning(
                                "agentcore_call_failed",
                                extra={
                                    "fields": {"status": upstream.status, "error_type": error_type, "detail": detail}
                                },
                            )
                            return
                        try:
                            while chunk := await upstream.content.readany():
                                begun = True
                                yield chunk
                        except aiohttp.ClientError as exc:
                            # Broke off before its first byte: no environment yet. Silence is not that
                            # (aiohttp's timeout is a ClientError as well): it ends the attempts, below.
                            if begun or isinstance(exc, TimeoutError):
                                raise
                        if begun:
                            return
            except (aiohttp.ClientError, TimeoutError) as exc:
                if begun:
                    raise
                note(request, resend_error=type(exc).__name__)
                return
            # No environment yet (a refusal, or the empty answer again): the next attempt, if there is time.


@dataclass(frozen=True)
class _Invocation:
    """What it takes to send an invocation once more: everything but the signature, which is made per attempt."""

    url: str
    headers: Mapping[str, str]
    body: bytes
    credentials: Any
    timeout: aiohttp.ClientTimeout


def _is_event_stream(content_type: str) -> bool:
    return content_type.split(";", 1)[0].strip().lower() == "text/event-stream"


async def _no_environment_yet(
    upstream: aiohttp.ClientResponse, *, mcp: bool, waiting: bool
) -> tuple[bool, bytes | None]:
    """Whether ``upstream`` is AgentCore having no environment for the session yet, and what was read to tell.

    ``waiting``: the entry is already waiting for a new environment (after a cut, or after a first refusal);
    otherwise this is a first answer and only the refusal that says so itself counts. See "A request that is
    refused because the environment is not there". The bytes returned are the beginning of the body - the
    whole of it when it is no longer than ``_LOOK_BYTES`` - and are no longer in ``upstream.content``.
    """
    status = upstream.status
    if status == 409:
        error_type = upstream.headers.get("x-amzn-ErrorType", "").split(":", 1)[0]
        return waiting and error_type == RETRYABLE_CONFLICT, None
    if status == _NO_RUNTIME_YET_STATUS:
        if waiting:
            return True, None
        read = await read_up_to(upstream.content, _LOOK_BYTES)
        return _NOT_READY_MARK in read, read
    content_type = upstream.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
    if mcp and status == 200 and content_type == "application/json":
        read = await read_up_to(upstream.content, _LOOK_BYTES)
        return _is_jsonrpc_refusal(read, waiting=waiting), read
    return False, None


def _is_jsonrpc_refusal(read: bytes, *, waiting: bool) -> bool:
    """Whether a JSON answer of the MCP runtime's route is AgentCore's JSON-RPC form of "no environment yet"."""
    if len(read) > _LOOK_BYTES:
        return False  # only the beginning of a longer answer: the runtime's own
    answer = _sent(read)
    error = answer.get("error") if isinstance(answer, dict) else None
    if not isinstance(error, dict):
        return False
    code, message = error.get("code"), error.get("message")
    message = message if isinstance(message, str) else ""
    if isinstance(code, bool):
        return False
    if code == _JSONRPC_RUNTIME_CLIENT_ERROR:
        return waiting or _NOT_READY_MARK.decode() in message
    return code == _JSONRPC_CONFLICT and "please retry" in message.lower()


def _sent(request_body: bytes) -> object:
    """The request body as JSON, or ``None`` when it is not JSON."""
    try:
        return json.loads(request_body.decode("utf-8")) if request_body else None
    except (UnicodeDecodeError, ValueError):
        return None


def sent_again_after_a_cut(*, mcp: bool, request_body: bytes) -> bool:
    """Whether a request whose answer ended before its first byte is one the entry sends again.

    Only requests that are known to store nothing a second attempt would store twice; anything unknown is
    not. A question asked as a stream is not: see "An answer that ends before its first byte".
    """
    sent = _sent(request_body)
    if not isinstance(sent, dict):
        return False
    if mcp:
        method = sent.get("method")
        if method == "tools/call":
            params = sent.get("params")
            return isinstance(params, dict) and params.get("name") in REPLAYED_MCP_TOOLS
        return method in _REPLAYED_MCP_METHODS
    action = sent.get("action")
    if action is not None:
        return isinstance(action, str) and action in REPLAYED_SERVE_ACTIONS
    return not sent.get("stream")


def interrupted_farewell(*, mcp: bool, request_body: bytes) -> bytes | None:
    """The one message of an answer that ended before its first byte, or ``None`` if there is none to write.

    MCP runtime: a JSON-RPC error response for the request's ``id``; a body without one id to answer (a
    notification, a batch) has no such message. Question service: for a request that asked for a stream, an
    ``error`` event like the runtime's own, of the type the Playground shows as "interrupted, ask again" with
    its Retry button; for any other, the flat error the runtime itself answers such requests with.
    """
    return _farewell(mcp=mcp, request_body=request_body, error="StreamEnded", message=INTERRUPTED_MESSAGE)


def starting_farewell(*, mcp: bool, request_body: bytes) -> bytes | None:
    """The one message for a request AgentCore had no environment for, in the same formats; ``None`` likewise."""
    return _farewell(mcp=mcp, request_body=request_body, error="RuntimeStarting", message=STARTING_MESSAGE)


def _farewell(*, mcp: bool, request_body: bytes, error: str, message: str) -> bytes | None:
    sent = _sent(request_body)
    if mcp:
        identifier = sent.get("id") if isinstance(sent, dict) else None
        if isinstance(identifier, bool) or not isinstance(identifier, str | int):
            return None
        reply: dict[str, object] = {
            "jsonrpc": "2.0",
            "id": identifier,
            "error": {"code": -32000, "message": message},
        }
        return b"event: message\ndata: " + json.dumps(reply, separators=(",", ":")).encode("utf-8") + b"\n\n"
    request_id = sent.get("requestId") if isinstance(sent, dict) else None
    request_id = request_id if isinstance(request_id, str) else ""
    event: dict[str, object]
    if isinstance(sent, dict) and sent.get("stream"):
        event = {
            "type": "error",
            "requestId": request_id,
            "timestamp": datetime.now(UTC).isoformat(),
            "payload": {"error": error, "message": message, "statusCode": 503},
        }
    else:
        event = {"error": error, "message": message, "requestId": request_id, "statusCode": 503}
    return b"data: " + json.dumps(event, separators=(",", ":")).encode("utf-8") + b"\n\n"


def silence_farewell(*, mcp: bool, request_body: bytes, content_type: str, seconds: float) -> bytes | None:
    """The last thing written into an answer that has been silent for too long, or ``None`` if nothing can be.

    AgentCore drops an invocation that stays silent long enough without telling the caller, so the entry ends
    such a stream itself, earlier, and says so in the stream's own format - a client must not be left waiting on
    a connection that will never speak again, nor see a cut it cannot tell from a network fault.

    Serve runtime (``text/event-stream`` of typed envelopes): an ``error`` event like the runtime's own, type
    ``TimeoutError``, with the request id of the question when the body carried one.

    MCP runtime (streamable HTTP, ``text/event-stream`` of JSON-RPC messages): a JSON-RPC error response for the
    request's ``id``. A body without one id to answer (a notification, a batch) has no such message.

    An answer that is not an event stream has no place for a further message; the connection is cut instead.
    """
    if content_type.split(";", 1)[0].strip().lower() != "text/event-stream":
        return None
    try:
        sent = json.loads(request_body.decode("utf-8")) if request_body else None
    except (UnicodeDecodeError, ValueError):
        sent = None
    message = f"The answer stopped arriving and was ended after {seconds:g} seconds of silence. Please ask again."
    if mcp:
        identifier = sent.get("id") if isinstance(sent, dict) else None
        if isinstance(identifier, bool) or not isinstance(identifier, str | int):
            return None
        reply: dict[str, object] = {"jsonrpc": "2.0", "id": identifier, "error": {"code": -32000, "message": message}}
        return b"\n\nevent: message\ndata: " + json.dumps(reply, separators=(",", ":")).encode("utf-8") + b"\n\n"
    request_id = sent.get("requestId") if isinstance(sent, dict) else None
    event = {
        "type": "error",
        "requestId": request_id if isinstance(request_id, str) else "",
        "timestamp": datetime.now(UTC).isoformat(),
        "payload": {"error": "TimeoutError", "message": message, "statusCode": 504},
    }
    # The blank line first ends whatever partial event the runtime had begun.
    return b"\n\ndata: " + json.dumps(event, separators=(",", ":")).encode("utf-8") + b"\n\n"


def _copy(source: Mapping[str, str], target: MutableMapping[str, str], names: tuple[str, ...]) -> None:
    for name in names:
        value = source.get(name)
        if value is not None:
            target[name] = value
