"""``/api/`` when the API's methods are ``AWS_IAM`` (docs/cn/interfaces/api-auth.md, sections 2, 3 and 3.1).

API Gateway in a region without ICP filing serves only IAM-authenticated methods, so it cannot run COA's Lambda
authorizer. The entry does what API Gateway would have done: it finds the API resource of the request, asks the
authorizer function with the user's bearer token, and only on an allow calls the private API - signed with its own
role, carrying the authorizer's answer and the user's ``Authorization`` value in two headers of its own. A wrapper
in front of every integration Lambda checks that the caller is the entry's role and that the route in the answer is
the route API Gateway dispatched.

Nothing is cached, nothing is retried, and no token, header value or envelope is logged.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import Counter
from collections.abc import Callable
from urllib.parse import parse_qsl, unquote, urlsplit

import aiohttp
from aiohttp import web
from multidict import CIMultiDict
from yarl import URL

from .api_routes import ApiRoute, ApiRouteTable
from .authorizer import (
    AuthorizerAnswer,
    AuthorizerClient,
    AuthorizerQuestion,
    AuthorizerUnavailableError,
    authorizer_event,
    method_arn,
)
from .backends import API_INVOKE_URL, AUTHORIZER_FUNCTION_ARN, BackendRegistry, Backends
from .config import EntryConfig
from .envelope import ContextNotStringsError, ContextTooLargeError, build_envelope, encode_envelope
from .headers import forwardable_request_headers, forwardable_response_headers, forwarding_metadata
from .networks import shared_address_share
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
    note,
    read_body,
    relay,
)
from .server import mark_authenticated
from .sigv4 import CredentialSource, sign_request
from .tokens import ConfirmationUnavailableError, KeysUnavailableError, TokenError, UserGate

logger = logging.getLogger(__name__)

CONTEXT_HEADER = "X-Coa-Authorizer-Context"
USER_AUTHORIZATION_HEADER = "X-Coa-User-Authorization"
API_ID_HEADER = "x-apigw-api-id"  # selects an API on a VPC endpoint; never the client's to set
DEFAULT_USER_AGENT = "coa-entry"
MAX_AUTHORIZATION_BYTES = 8192
EXECUTE_API_SIGNING_NAME = "execute-api"

# Never taken from the client on this route: the entry's own two headers (any case; the underscore spelling is
# covered by forwardable_request_headers), the header that selects an API on a VPC endpoint, and Authorization,
# which on the way to the API is the entry's signature.
_DROPPED_FROM_CLIENT = (CONTEXT_HEADER, USER_AUTHORIZATION_HEADER, API_ID_HEADER, "Authorization", "Cookie")
_BODYLESS_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "DELETE"})
# At stop: how long a cancelled write is given to end (it does so at once; this only bounds the wait).
_CANCELLED_WRITE_GRACE_SECONDS = 2.0
# Methods whose request changes something: carried through to the API's answer if the client goes away.
_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

# The stock gateway responses, which the web app already handles.
_DENIED = {"Message": "User is not authorized to access this resource with an explicit deny"}
_UNAUTHORIZED = {"message": "Unauthorized"}


def fixed_json(status: int, body: object) -> web.Response:
    """A JSON answer whose body is exactly ``body`` (the contract fixes these texts)."""
    return web.Response(
        status=status,
        text=json.dumps(body, separators=(",", ":")),
        content_type="application/json",
        headers={"Cache-Control": "no-store"},
    )


async def admit_user(gate: UserGate | None, request: web.Request, authorization: str) -> web.Response | None:
    """The refusal for a request whose user the gate does not admit; ``None`` when it does.

    For ``/api/`` and ``/files/``. Nothing of the reason goes into the answer: it is in the request's log line.
    """
    if gate is None:
        note(request, backend_missing="token verification (ENTRY_OIDC_CONSOLE_AUDIENCE)")
        return fixed_json(503, {"message": "Service unavailable"})
    try:
        await gate.admit(authorization, request.remote or "")
    except TokenError as exc:
        note(request, auth_failure=exc.reason)
        return fixed_json(401, _UNAUTHORIZED)
    except KeysUnavailableError:
        note(request, auth_failure="keys unavailable")
        return fixed_json(503, {"message": "Service unavailable"})
    except ConfirmationUnavailableError:
        note(request, auth_failure="confirmation unavailable")
        return fixed_json(503, {"message": "Service unavailable"})
    return None


class AuthorizedApi:
    """Authorizes each ``/api/`` request with the authorizer function, then calls the private API signed."""

    def __init__(
        self,
        *,
        config: EntryConfig,
        registry: BackendRegistry,
        session: aiohttp.ClientSession,
        credentials: Callable[[], CredentialSource],
        authorizer: AuthorizerClient,
        routes: ApiRouteTable,
        user_gate: UserGate | None = None,
    ) -> None:
        """Create the handler. Without ``user_gate`` every operation that needs a user answers 503."""
        self._user_gate = user_gate
        self._config = config
        self._registry = registry
        self._session = session
        self._credentials = credentials
        self._authorizer = authorizer
        self._routes = routes
        # Request-body bytes set aside for /api/ calls in flight.
        # Writes going on after their client went away (see ``handle``).
        self._detached: set[asyncio.Future[web.StreamResponse]] = set()
        self._detached_by_address: Counter[str] = Counter()
        self._stopped = False
        self.body_budget = BodyBudget(
            "api",
            config.api_body_budget_bytes,
            user_share_bytes=config.api_body_user_share_bytes,
            address_share_bytes=config.api_body_address_share_bytes,
            shared_addresses=frozenset(config.shared_addresses),
        )

    async def handle(self, request: web.Request, upstream_target: str) -> web.StreamResponse:
        """``/api/<rest>``; a write is carried through to the API's answer even if its client goes away.

        The listener cancels the handler of a connection that is lost, which is right for a read. A write is
        different: behind API Gateway alone, a request that has arrived runs to its end whatever the browser
        does next, and a user who clicks "Approve" and moves on expects it done. The entry adds a round trip to
        the authorizer before the API is called; a client that leaves during it would lose the write without a trace.

        So for POST, PUT, PATCH and DELETE the work runs as its own task and the handler only waits for it. If
        the client goes away the task goes on - authorizer, then the API - with every check and limit it had:
        nothing is forwarded that the authorizer did not allow, and a body that had not arrived completely
        cannot be forwarded and is not (reading it fails at once, the connection being gone). It ends with the
        API's answer or its time limit, and gives back what it had set aside. A request without its client
        holds no connection, so their number is bounded separately (in total and per address); beyond that a
        write is cancelled with its client, as a read is.
        """
        if request.method not in _WRITE_METHODS:
            return await self._handle(request, upstream_target)
        work = asyncio.ensure_future(self._handle(request, upstream_target))
        try:
            return await asyncio.shield(work)
        except asyncio.CancelledError:
            if not work.done() and not self._detach(request, work):
                work.cancel()
            raise

    async def finish_detached(self, timeout: float) -> None:
        """At stop: give the writes going on without their client ``timeout`` seconds, then end the rest.

        Called before the outgoing session is closed - a write waiting for the authorizer or the API would
        otherwise fail on a closed session and be lost although a moment more would have finished it. From
        here on nothing is carried any more: a write that could not complete is not said to be carried.
        """
        self._stopped = True
        pending = set(self._detached)
        if not pending:
            return
        done, late = await asyncio.wait(pending, timeout=timeout)
        for work in late:
            work.cancel()
        if late:
            # Let them end: each gives back what it held and writes its line before the session is closed.
            # A cancelled write ends at once; the bound is there so that one which did not cannot hold the stop.
            await asyncio.wait(late, timeout=_CANCELLED_WRITE_GRACE_SECONDS)
        logger.info(
            "writes_without_client_at_stop",
            extra={"fields": {"finished": len(done), "cancelled": len(late), "waited_seconds": timeout}},
        )

    def _detach(self, request: web.Request, work: asyncio.Future[web.StreamResponse]) -> bool:
        """Let ``work`` go on without its client, if there is room; say so in the log when it ends."""
        address = request.remote or ""
        if self._stopped:
            note(request, carried=False, refused="the entry is stopping")
            return False
        per_address = self._config.api_detached_writes_per_address
        if address in self._config.shared_addresses:
            per_address = shared_address_share(self._config.api_detached_writes, per_address)
        if len(self._detached) >= self._config.api_detached_writes or self._detached_by_address[address] >= per_address:
            note(request, carried=False, refused="too many writes going on without their client")
            return False
        loop = asyncio.get_running_loop()
        left_at = loop.time()
        self._detached.add(work)
        self._detached_by_address[address] += 1
        note(request, carried=True)

        def finished(done: asyncio.Future[web.StreamResponse]) -> None:
            self._detached.discard(done)
            self._detached_by_address[address] -= 1
            if self._detached_by_address[address] <= 0:
                del self._detached_by_address[address]
            state = request.get(STATE_KEY, {})
            fields: dict[str, object] = {
                name: state[name]
                for name in ("request_id", "api_resource", "user", "authorizer", "upstream_status", "upstream_error")
                if name in state
            }
            fields["method"] = request.method
            fields["forwarded"] = "upstream_status" in state
            fields["after_client_left_ms"] = round((loop.time() - left_at) * 1000, 1)
            if done.cancelled():
                fields["ended"] = "cancelled"
            elif done.exception() is not None:
                # For example a body that had not arrived completely when the client left.
                fields["ended"] = type(done.exception()).__name__
            elif "upstream_status" not in state:
                fields["ended"] = f"refused {done.result().status}"  # the answer nobody was there to receive
            logger.info("write_finished_without_client", extra={"fields": fields})

        work.add_done_callback(finished)
        return True

    async def _handle(self, request: web.Request, upstream_target: str) -> web.StreamResponse:
        """``/api/<rest>``: route, authorize, sign, forward. ``upstream_target`` is the raw target after ``/api``.

        Every refusal that needs nothing but the request head comes first, and the authorizer is asked before
        anything is read from the socket for the body. One exception, which reads nothing: a write's body that
        has already arrived whole is taken out of the HTTP layer's buffer first, token or no token (see below
        and ``handle``); it is dropped with the refusal if the caller is not allowed.
        """
        raw_path, _, raw_query = upstream_target.partition("?")
        route = self._routes.match(request.method, raw_path)
        if route is None:
            note(request, refused="no such API route")
            return fixed_json(404, {"message": "Not found"})
        note(request, api_resource=route.resource)
        if carries_aws_query_name(raw_query):
            note(request, refused="X-Amz- query parameter")
            return fixed_json(400, {"message": "Bad request"})

        backends = self._registry.current
        missing = _missing_backend(backends, route)
        if missing is not None:
            note(request, backend_missing=self._registry.parameter_name(missing))
            return fixed_json(
                503, {"message": "The API is not available yet: it has not been registered with the entry."}
            )
        assert backends.api_invoke_url is not None  # noqa: S101

        try:
            length = declared_length(request)
        except web.HTTPBadRequest:
            return fixed_json(400, {"message": "Bad request"})
        if length is not None and length > self._config.max_api_body_bytes:
            return fixed_json(413, {"message": "Request body too large."})

        own_headers: dict[str, str] = {}
        caller = ""
        # A write's body that has already arrived completely is taken now, before the authorizer is asked.
        # Nothing is read from the socket for it - these are bytes the HTTP layer already holds (flow control
        # stops it at 128 KiB) - but once the client has gone they can no longer be had from the request, and
        # a write is carried through without its client (see ``handle``).
        arrived: bytes | None = None
        if request.method in _WRITE_METHODS and request.can_read_body and request.content.is_eof():
            arrived = request.content.read_nowait()
        carries_body = bool(length) or arrived is not None or request.can_read_body
        if route.authenticated:
            authorization = request.headers.get("Authorization")
            if authorization is None:
                return fixed_json(401, _UNAUTHORIZED)
            if len(authorization.encode("utf-8", errors="surrogateescape")) > MAX_AUTHORIZATION_BYTES:
                return fixed_json(431, {"message": "Request header too large"})
            # Whose request this is, before the authorizer is asked what that user may do: the token the
            # console's back end put on it, from the console host's address, still good at the identity
            # provider. The authorizer function verifies the signature and the audience again.
            refusal = await admit_user(self._user_gate, request, authorization)
            if refusal is not None:
                return refusal
            refusal, caller = await self._authorize(request, route, raw_path, raw_query, authorization, own_headers)
            if refusal is not None:
                return refusal
            if not route.takes_body and carries_body:
                # The API model gives this operation no request body (every GET and DELETE): none is read, and
                # none is set aside for - such a route, open to every signed-in user, is not a place to park one.
                return fixed_json(400, {"message": "Bad request"})
        elif carries_body:
            # The health probe and preflights go to mock integrations and are served to anybody: they carry no
            # body, and the entry does not read one for an unauthenticated caller.
            return fixed_json(400, {"message": "Bad request"})

        if not route.authenticated or (request.method in _BODYLESS_METHODS and not carries_body):
            return await self._call(
                request, backends.api_invoke_url + raw_path, wire_query(raw_query), b"", own_headers
            )

        # The body is held whole from here until the API has answered (its hash is signed). Authorized users
        # share one budget for that, so that no number of large uploads - they are never evicted - can take the
        # task's memory: what a request may need is set aside first, and given back when it is over. And no one
        # user or address can set aside more than its share of it, so one caller cannot stop the others' writes.
        reserved = length if length is not None else self._config.max_api_body_bytes
        if arrived is not None:
            reserved = len(arrived)
        try:
            hold = self.body_budget.take(reserved, user=caller, address=request.remote or "")
        except ShareExhaustedError:
            return caller_busy_response(request)
        except BudgetExhaustedError:
            return busy_response(request, "The API is busy. Try again shortly.")
        try:
            try:
                body = arrived if arrived is not None else await self._body(request)
            except BodyTooLargeError:
                return fixed_json(413, {"message": "Request body too large."})
            except BodyTimeoutError:
                return body_timeout_response(request)
            hold.shrink_to(len(body))  # a chunked body is usually smaller than the limit set aside for it
            return await self._call(
                request, backends.api_invoke_url + raw_path, wire_query(raw_query), body, own_headers
            )
        finally:
            hold.release()

    async def _authorize(
        self,
        request: web.Request,
        route: ApiRoute,
        raw_path: str,
        raw_query: str,
        authorization: str,
        own_headers: dict[str, str],
    ) -> tuple[web.Response | None, str]:
        """Ask the authorizer; fill ``own_headers`` on an allow, return the refusal otherwise.

        The second value names the caller for the body budget's per-user share: the context's ``sub``, or the
        policy's principal when the context has none.
        """
        backends = self._registry.current
        assert backends.authorizer is not None and backends.api_gateway is not None  # noqa: S101
        question = AuthorizerQuestion(
            http_method=route.method,
            resource=route.resource,
            path=raw_path,
            path_parameters=route.path_parameters,
            query_string=raw_query,
        )
        arn = method_arn(
            function=backends.authorizer,
            region=self._config.region,
            api_id=backends.api_gateway.api_id,
            stage=backends.api_gateway.stage,
            method=route.method,
            path=raw_path,
        )
        try:
            answer = await self._authorizer.ask(
                backends.authorizer, authorizer_event(question, arn=arn, authorization=authorization)
            )
        except AuthorizerUnavailableError:
            note(request, authorizer="unavailable")
            return fixed_json(500, {"message": "Internal server error"}), ""
        note(request, authorizer="allow" if answer.allowed else "deny", authorizer_ms=answer.latency_ms)
        if not answer.allowed:
            return fixed_json(403, _DENIED), ""
        try:
            own_headers[CONTEXT_HEADER] = encode_envelope(_envelope(answer, route))
        except ContextNotStringsError:
            # Not converted by guessing: the wrapper refuses a non-string value anyway.
            logger.error("authorizer_context_not_strings", extra={"fields": {"resource": route.resource}})
            return fixed_json(403, {"message": "Forbidden"}), ""
        except ContextTooLargeError:
            logger.error("authorizer_context_too_large", extra={"fields": {"resource": route.resource}})
            return fixed_json(403, {"message": "Authorization context too large"}), ""
        own_headers[USER_AUTHORIZATION_HEADER] = authorization
        caller = str(answer.principal_id)
        if isinstance(answer.context, dict) and isinstance(answer.context.get("sub"), str):
            caller = answer.context["sub"]
            note(request, user=caller)
        # From here on the request belongs to an authorized user: it waits for the API (up to its 29 s) without
        # being evicted at a connection cap. Its answer is an ordinary response, so the send deadline stays.
        mark_authenticated(request, streamed_answer=False)
        return None, caller

    async def _body(self, request: web.Request) -> bytes:
        """The whole request body (its SHA-256 is part of the signature), within the route's limits."""
        limits = BodyLimits(
            max_bytes=self._config.max_api_body_bytes,
            idle_seconds=self._config.body_idle_timeout_seconds,
            total_seconds=self._config.body_timeout_seconds,
            min_bytes_per_second=self._config.body_min_bytes_per_second,
            rate_grace_seconds=self._config.body_rate_grace_seconds,
        )
        return await read_body(request, limits)

    async def _call(
        self, request: web.Request, url: str, query: str, body: bytes, own_headers: dict[str, str]
    ) -> web.StreamResponse:
        """Send the signed request once (never retried) and relay the answer. ``url`` has no query string."""
        headers = self._forwarded_headers(request)
        for name, value in own_headers.items():
            headers[name] = value
        source = self._credentials()
        frozen = await asyncio.get_running_loop().run_in_executor(None, source.get_frozen_credentials)
        # Signed: host, x-amz-date, x-amz-security-token, the body's hash and the entry's own headers. The
        # headers passed through from the client are not part of the signature.
        signature = sign_request(
            method=request.method,
            url=url,
            headers=own_headers,
            body=body,
            credentials=frozen,
            region=self._config.region,
            service=EXECUTE_API_SIGNING_NAME,
            query=query_pairs(query),
        )
        for name, value in signature.items():
            headers[name] = value
        headers["Host"] = urlsplit(url).netloc  # the signed host, also when a test connects elsewhere
        timeout = aiohttp.ClientTimeout(total=self._config.api_timeout_seconds, connect=5)
        try:
            async with self._session.request(
                request.method,
                URL(self._connect_url(url) + ("?" + query if query else ""), encoded=True),  # as signed
                headers=headers,
                data=body if body else None,
                timeout=timeout,
                allow_redirects=False,
            ) as upstream:
                note(request, upstream_status=upstream.status)
                transport = request.transport
                if transport is None or transport.is_closing():
                    # The client has gone (a write carried through): the API has done its work and answered;
                    # there is nobody to relay the answer to.
                    return web.Response(status=upstream.status)
                response_headers = forwardable_response_headers(upstream.headers)
                response_headers.setdefault("X-Content-Type-Options", "nosniff")
                return await relay(request, upstream, response_headers)
        except TimeoutError:
            return fixed_json(504, {"message": "The API did not answer in time."})
        except aiohttp.ClientError as exc:
            note(request, upstream_error=type(exc).__name__)
            return fixed_json(502, {"message": "The API could not be reached."})

    def _connect_url(self, url: str) -> str:
        """Where the request is sent: the invoke URL itself, unless a test points the entry at a local fake."""
        override = self._config.api_connect_url
        if not override:
            return url
        parts = urlsplit(url)
        return override + parts.path

    def _forwarded_headers(self, request: web.Request) -> CIMultiDict[str]:
        """The client's end-to-end headers, minus what the entry never forwards, plus what it writes itself."""
        headers = forwardable_request_headers(request.headers, drop=_DROPPED_FROM_CLIENT)
        for name in ("Host", "Content-Length"):
            headers.popall(name, None)
        # Names that mean something to AWS belong to the entry's signed call alone: a client's copy (an
        # invocation type, a target, a trace id, an API key) would travel unsigned next to the signature.
        for name in {name for name in headers if _is_aws_name(name.lower().replace("_", "-"))}:
            headers.popall(name, None)
        # Written by the entry: the address it saw, nothing a client said. The API's rate rule keys on it.
        headers.update(
            forwarding_metadata(
                client_ip=request.remote or "",
                public_host=self._config.public_host,
                public_port=self._config.public_port,
            )
        )
        if not headers.get("User-Agent"):
            headers["User-Agent"] = DEFAULT_USER_AGENT  # the API's web ACL blocks a request without one
        return headers


def _is_aws_name(lowered: str) -> bool:
    return lowered.startswith(("x-amz-", "x-amzn-")) or lowered == "x-api-key"


def carries_aws_query_name(raw_query: str) -> bool:
    """Whether the query string has a parameter named ``X-Amz-…`` (any case, any encoding).

    Those names are how a presigned request carries its signature; the entry signs in headers, and a client's
    ``X-Amz-Signature`` or ``X-Amz-Security-Token`` in the query would be signed into the call as data while
    looking like a second set of credentials to whatever reads it.
    """
    return any(name.lower().startswith("x-amz-") for name, _ in parse_qsl(raw_query, keep_blank_values=True))


def wire_query(raw_query: str) -> str:
    """The query string as it is sent to the API: the client's, with ``+`` written as ``%20``.

    A browser's form encoding writes a space as ``+`` (``URLSearchParams`` does, and the web app builds its
    queries with it). SigV4 has one spelling for a space, ``%20``, and what a verifier makes of a literal ``+``
    is not something to stake every search request on. ``%20`` means the same to a server that reads ``+`` as a
    space, and is the only spelling whose signature is not in doubt. A literal plus sign arrives as ``%2B`` and
    is not touched. Nothing else of the query is changed.
    """
    return raw_query.replace("+", "%20")


def query_pairs(query: str) -> list[tuple[str, str]]:
    """Decoded ``(name, value)`` pairs of a query string, for the signer's canonical form."""
    if not query:
        return []
    pairs = []
    for pair in query.split("&"):
        name, _, value = pair.partition("=")
        pairs.append((unquote(name), unquote(value)))
    return pairs


def _envelope(answer: AuthorizerAnswer, route: ApiRoute) -> dict[str, object]:
    return build_envelope(
        principal_id=answer.principal_id,
        context=answer.context,
        http_method=route.method,
        resource=route.resource,
        path_parameters=route.path_parameters,
        integration_latency_ms=answer.latency_ms,
    )


def _missing_backend(backends: Backends, route: ApiRoute) -> str | None:
    """The parameter (leaf name) without which this request cannot be served, if any."""
    if backends.api_invoke_url is None or backends.api_gateway is None:
        return API_INVOKE_URL
    if route.authenticated and backends.authorizer is None:
        return AUTHORIZER_FUNCTION_ARN
    return None
