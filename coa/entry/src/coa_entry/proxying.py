"""Pieces every forwarding route uses: bounded request bodies, unbuffered response relay, JSON error bodies."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections import Counter
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Mapping
from dataclasses import dataclass

import aiohttp
from aiohttp import ClientResponse, web
from multidict import CIMultiDict

from .networks import shared_address_share
from .server import mark_body_incomplete

logger = logging.getLogger(__name__)

STATE_KEY: web.RequestKey[dict] = web.RequestKey("coa_entry_state", dict)
"""Per-request facts for the access log (route, upstream status, user). Never holds a token."""


class BodyTooLargeError(Exception):
    """The request body exceeds the limit of its route."""


def note(request: web.Request, **facts: object) -> None:
    """Record facts about this request for the access log."""
    request.setdefault(STATE_KEY, {}).update(facts)


def json_error(status: int, message: str, *, headers: Mapping[str, str] | None = None, **extra: object) -> web.Response:
    """A small JSON error body. ``message`` is written by the entry; it never echoes upstream or client text."""
    body = {"message": message, **extra}
    return web.Response(
        status=status,
        text=json.dumps(body),
        content_type="application/json",
        headers={"Cache-Control": "no-store", **(headers or {})},
    )


def declared_length(request: web.Request) -> int | None:
    """The request's Content-Length, or ``None`` when the body is chunked or absent."""
    raw = request.headers.get("Content-Length")
    if raw is None:
        return None
    try:
        value = int(raw)
    except ValueError as exc:
        raise web.HTTPBadRequest(text="invalid Content-Length") from exc
    if value < 0:
        raise web.HTTPBadRequest(text="invalid Content-Length")
    return value


class BodyTimeoutError(Exception):
    """The client sent its request body too slowly."""


BUSY_CODE = "EntryBusy"
CALLER_BUSY_CODE = "EntryCallerBusy"
BUSY_RETRY_AFTER_SECONDS = 2


class BudgetExhaustedError(Exception):
    """The bodies of all requests in flight have used up the budget."""


class ShareExhaustedError(Exception):
    """This caller - the user, or the address - already holds its share of the budget."""


class BodyHold:
    """What one request has set aside in a ``BodyBudget``; ``release`` gives it back (once)."""

    def __init__(self, budget: BodyBudget, amount: int, user: str, address: str) -> None:
        """Created by ``BodyBudget.take`` only."""
        self._budget = budget
        self.amount = amount
        self._user = user
        self._address = address

    def shrink_to(self, amount: int) -> None:
        """Keep only ``amount`` bytes set aside (a body turned out smaller than what was set aside for it)."""
        if amount < self.amount:
            self._budget._return(self.amount - amount, self._user, self._address)  # noqa: SLF001
            self.amount = amount

    def release(self) -> None:
        """Give everything back."""
        self._budget._return(self.amount, self._user, self._address)  # noqa: SLF001
        self.amount = 0


class BodyBudget:
    """The most request-body bytes one kind of authenticated request may make the entry hold at one time.

    Requests of verified users are never closed to make room, so the connection caps do not bound what their
    bodies take together. A request sets its share aside before a byte of the body is read and gives it back
    when it is over; one that does not fit is told to come back, which is not an outage.

    One caller cannot use the budget up for everybody: what one user (the token's ``sub``) and what one source
    address may have set aside at a time are bounded separately, well below the whole. A request over its
    caller's share is refused for that caller (``ShareExhaustedError``, answered 429) and takes nothing from
    what is left for the others; only when the requests of many callers together fill the budget is a request
    refused as busy (``BudgetExhaustedError``, answered 503). Every refusal is logged with a running count.
    """

    def __init__(
        self,
        name: str,
        limit_bytes: int,
        *,
        user_share_bytes: int,
        address_share_bytes: int,
        shared_addresses: frozenset[str] = frozenset(),
    ) -> None:
        """``name`` says which budget this is in the log (``api`` or ``agentcore``).

        An address in ``shared_addresses`` (the Launchpad console's host, which carries every console user)
        may have half of the budget set aside instead of ``address_share_bytes``; each of its users is still
        bound by ``user_share_bytes``, which is keyed by the token's subject, not by the address.
        """
        self.name = name
        self.limit_bytes = limit_bytes
        self.user_share_bytes = user_share_bytes
        self.address_share_bytes = address_share_bytes
        self.shared_addresses = shared_addresses
        self.held_bytes = 0
        self._by_user: Counter[str] = Counter()
        self._by_address: Counter[str] = Counter()
        self.refused = 0  # since the process started: the budget was full
        self.refused_callers = 0  # since the process started: a caller was over its share

    def take(self, amount: int, *, user: str, address: str) -> BodyHold:
        """Set ``amount`` bytes aside for a request of ``user`` from ``address``, or raise and set nothing aside."""
        address_share = self.address_share_bytes
        if address in self.shared_addresses:
            address_share = shared_address_share(self.limit_bytes, self.address_share_bytes)
        for scope, held, share in (
            ("user", self._by_user[user], self.user_share_bytes),
            ("address", self._by_address[address], address_share),
        ):
            if held + amount > share:
                self.refused_callers += 1
                logger.warning(
                    "body_share_exhausted",
                    extra={
                        "fields": {
                            "budget": self.name,
                            "scope": scope,
                            "share_bytes": share,
                            "held_bytes": held,
                            "asked_bytes": amount,
                            "refused_since_start": self.refused_callers,
                        }
                    },
                )
                raise ShareExhaustedError
        if self.held_bytes + amount > self.limit_bytes:
            self.refused += 1
            logger.warning(
                "body_budget_exhausted",
                extra={
                    "fields": {
                        "budget": self.name,
                        "limit_bytes": self.limit_bytes,
                        "held_bytes": self.held_bytes,
                        "asked_bytes": amount,
                        "callers": len(self._by_user),
                        "refused_since_start": self.refused,
                    }
                },
            )
            raise BudgetExhaustedError
        self.held_bytes += amount
        self._by_user[user] += amount
        self._by_address[address] += amount
        return BodyHold(self, amount, user, address)

    def _return(self, amount: int, user: str, address: str) -> None:
        self.held_bytes -= amount
        for held, key in ((self._by_user, user), (self._by_address, address)):
            held[key] -= amount
            if held[key] <= 0:
                del held[key]


def busy_response(request: web.Request, message: str) -> web.Response:
    """503 for a request that found its body budget used up: ``code`` and ``Retry-After`` say "busy, retry"."""
    note(request, refused="request body budget exhausted")
    return _retry_later(503, message, BUSY_CODE)


def caller_busy_response(request: web.Request) -> web.Response:
    """429 for a caller that already holds its share of a body budget: this caller is asked to wait, nobody else."""
    note(request, refused="request body share exhausted")
    return _retry_later(
        429,
        "Too many request bodies in progress for this user or address. Wait for them to finish and try again.",
        CALLER_BUSY_CODE,
    )


def _retry_later(status: int, message: str, code: str) -> web.Response:
    return web.Response(
        status=status,
        text=json.dumps({"message": message, "code": code}, separators=(",", ":")),
        content_type="application/json",
        headers={"Cache-Control": "no-store", "Retry-After": str(BUSY_RETRY_AFTER_SECONDS)},
    )


@dataclass(frozen=True, slots=True)
class BodyLimits:
    """Size and time limits for reading one request body."""

    max_bytes: int
    idle_seconds: float
    total_seconds: float
    # Minimum progress: once ``rate_grace_seconds`` have passed, the body received so far must amount to at
    # least ``min_bytes_per_second`` for every second since. 0 switches the rule off.
    min_bytes_per_second: float = 0.0
    rate_grace_seconds: float = 5.0


_PROGRESS_CHECK_SECONDS = 1.0


async def _chunks(request: web.Request, limits: BodyLimits) -> AsyncIterator[bytes]:
    """The request body chunk by chunk, within the size limit, both deadlines and the minimum rate."""
    loop = asyncio.get_running_loop()
    started = loop.time()
    deadline = started + limits.total_seconds
    last_chunk_at = started
    total = 0
    # From here until the body is complete the request is waiting on its client (see server.stalled_since).
    mark_body_incomplete(request, True)
    try:
        while True:
            now = loop.time()
            remaining = deadline - now
            if remaining <= 0:
                raise BodyTimeoutError
            silent_for = now - last_chunk_at
            if silent_for >= limits.idle_seconds:
                raise BodyTimeoutError
            elapsed = now - started
            if (
                limits.min_bytes_per_second > 0
                and elapsed > limits.rate_grace_seconds
                and total < limits.min_bytes_per_second * elapsed
            ):
                raise BodyTimeoutError
            try:
                chunk = await asyncio.wait_for(
                    request.content.readany(),
                    min(limits.idle_seconds - silent_for, remaining, _PROGRESS_CHECK_SECONDS),
                )
            except TimeoutError:
                continue  # the checks at the top of the loop decide
            if not chunk:
                return
            last_chunk_at = loop.time()
            total += len(chunk)
            if total > limits.max_bytes:
                raise BodyTooLargeError
            yield chunk
    finally:
        mark_body_incomplete(request, False)


async def read_body(request: web.Request, limits: BodyLimits) -> bytes:
    """Read the whole request body; raise ``BodyTooLargeError`` or ``BodyTimeoutError`` beyond the limits."""
    length = declared_length(request)
    if length is not None and length > limits.max_bytes:
        raise BodyTooLargeError
    return b"".join([chunk async for chunk in _chunks(request, limits)])


async def read_up_to(content: aiohttp.StreamReader, limit: int) -> bytes:
    """An upstream body up to its end, or its first ``limit + 1`` bytes if it is longer than ``limit``.

    ``StreamReader.read(n)`` returns what has arrived so far, which for an answer that comes in several pieces
    (any answer larger than a TLS record, and smaller ones at the network's whim) is only its beginning.
    """
    pieces: list[bytes] = []
    held = 0
    while held <= limit:
        piece = await content.read(limit + 1 - held)
        if not piece:
            break
        pieces.append(piece)
        held += len(piece)
    return b"".join(pieces)


def iter_body(request: web.Request, limits: BodyLimits) -> AsyncIterator[bytes]:
    """Yield the request body as it arrives, within the same limits."""
    return _chunks(request, limits)


def body_timeout_response(request: web.Request) -> web.Response:
    """408, and the connection is not reused: whatever the client sends later is not a new request."""
    note(request, refused="request body too slow")
    response = json_error(408, "Request body not received in time.", headers={"Connection": "close"})
    response.force_close()
    return response


async def relay(
    request: web.Request,
    upstream: ClientResponse,
    headers: CIMultiDict[str],
    *,
    status: int | None = None,
    on_silence: Callable[[], bytes | None] | None = None,
    instead_of_nothing: Callable[[], AsyncGenerator[bytes]] | None = None,
    prefix: bytes = b"",
) -> web.StreamResponse:
    """Send an upstream response to the client chunk by chunk, as the chunks arrive.

    ``prefix``: the beginning of the upstream's body that the caller has already read from it; it is sent first.

    ``on_silence``: called when the upstream has been silent for the read timeout in the middle of the stream.
    If it returns bytes they are written as the last thing in the stream, which is then ended properly - an
    error the client can read in the stream's own format - instead of the connection being cut.

    ``instead_of_nothing``: called when the upstream's body ended, or broke off, before its first byte. What it
    yields is sent as the body. If it yields nothing the connection is cut: a route that passes this has said
    that an empty body is not an answer, so the client must not get one that looks complete. A failure while
    it yields is handled as a failure of the upstream in mid-stream is.

    Nothing is accumulated: each read from the upstream socket is written to the client before the next read, which
    is what server-sent events and the MCP streamable-HTTP transport need. If the client goes away the write fails
    (or the handler is cancelled); either way the caller's ``async with`` closes the upstream connection.
    """
    response = web.StreamResponse(status=status if status is not None else upstream.status, headers=headers)
    await response.prepare(request)
    sent = 0

    def cut_the_connection() -> None:
        # The status line is already on the wire, so the only honest signal left is to cut the connection:
        # the client then sees a truncated body instead of a silently complete-looking one.
        response.force_close()
        if request.transport is not None:
            request.transport.close()

    try:
        if prefix:
            await response.write(prefix)
            sent = len(prefix)
        nothing_came = False
        while True:
            try:
                chunk = await upstream.content.readany()
            except aiohttp.ClientError as exc:
                # A read that timed out is silence, not an end (aiohttp's timeout is a ClientError as well):
                # it is handled below, as it is in mid-stream.
                if sent or instead_of_nothing is None or isinstance(exc, TimeoutError):
                    raise
                nothing_came = True  # broke off before its first byte: the same to the client as ending there
                break
            if not chunk:
                nothing_came = sent == 0 and instead_of_nothing is not None
                break
            await response.write(chunk)
            sent += len(chunk)
        if nothing_came and instead_of_nothing is not None:
            note(request, upstream_ended="before the first byte")
            async with contextlib.aclosing(instead_of_nothing()) as chunks:
                async for chunk in chunks:
                    await response.write(chunk)
                    sent += len(chunk)
            if not sent:
                cut_the_connection()
                return response
        await response.write_eof()
    except (ConnectionResetError, ConnectionAbortedError):
        note(request, client_disconnected=True)
    except (aiohttp.ClientError, TimeoutError) as exc:
        note(request, upstream_error=f"{type(exc).__name__} mid-stream")
        farewell = on_silence() if on_silence is not None and isinstance(exc, TimeoutError) else None
        if farewell is not None:
            # The stream's format has a way to say "this ended in an error": say it, then end the stream.
            note(request, stream_ended_by="idle timeout")
            with contextlib.suppress(ConnectionResetError, ConnectionAbortedError):
                await response.write(farewell)
                sent += len(farewell)
                await response.write_eof()
        else:
            cut_the_connection()
    finally:
        note(request, bytes_sent=sent)
    return response
