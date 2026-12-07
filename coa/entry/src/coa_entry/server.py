"""The listener: connection limits and read deadlines that aiohttp's server does not have.

The entry is one task behind a network load balancer (no WAF in front). Without these, a client can hold sockets
open for ever by sending nothing, or a few bytes at a time, and take sign-in and the API down
together. The limits apply while the entry is *waiting for a request*; a response that is being streamed, however
long it runs, is not subject to them.

At a connection cap the listener does not refuse the newcomer while somebody else is merely parked: it closes a
connection that is waiting between requests (HTTP allows a server to do that at any time) and admits the new one.
If there is none, it closes a connection whose request is *stalled on the client* - a request head or body that
has stopped arriving, a response the client is not reading - unless that request has been authenticated. A
refusal happens only when every connection is doing work, or belongs to an authenticated request.

"Stalled on the client" is never said of a request the entry itself is still working on (waiting for the API, the
identity provider or a runtime), and an authenticated ``/agentcore/`` request is exempt from both the eviction and
the send deadline: its stream may be silent, or unread, for minutes.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import ssl
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass

from aiohttp import web, web_fileresponse
from aiohttp.web_protocol import RequestHandler

from .networks import is_internal_address, shared_address_share

logger = logging.getLogger(__name__)

# Files are sent through the ordinary write path - as they are under TLS in any case - and not with sendfile(),
# so that the transport's flow control, which is how the listener sees a client that is not reading, works the
# same with and without TLS.
web_fileresponse.NOSENDFILE = True  # type: ignore[misc]

# The load balancer drops a TCP flow that is silent for its idle timeout (350 s by default). Keep-alive probes
# count as traffic on a TCP listener, so a long answer with quiet periods survives.
_TCP_KEEPALIVE_IDLE_SECONDS = 60
_TCP_KEEPALIVE_INTERVAL_SECONDS = 20
_TCP_KEEPALIVE_PROBES = 5

_REFUSAL = (
    b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: text/plain\r\nContent-Length: 21\r\n"
    b"Retry-After: 5\r\nConnection: close\r\n\r\nToo many connections\n"
)


@dataclass(frozen=True, slots=True)
class Limits:
    """Deadlines (seconds) and connection caps of the listener."""

    tls_handshake_timeout: float = 10.0
    # From the first byte of a request (or from connect, for a new connection) to its complete header block.
    header_timeout: float = 10.0
    # A connection that has answered a request and is waiting, silently, for the next one.
    keepalive_timeout: float = 60.0
    max_connections: int = 2000
    # Small against the total on purpose: it takes max_connections / max_connections_per_address addresses to
    # reach the total. Behind one shared (NAT) address this is the budget of everybody behind it; at the cap
    # their own idle connections are recycled, so they are slowed down, not locked out.
    max_connections_per_address: int = 50
    # Addresses the deployment names as shared by many users (the Launchpad console's host: every console
    # user's requests arrive from it). Such an address may hold half of the total instead of the cap above;
    # see networks.SHARED_ADDRESS_FRACTION. Everything else about a cap applies to it unchanged.
    shared_addresses: frozenset[str] = frozenset()
    # Slots that only callers inside the VPC may take (the load balancer's health checks come from there), so
    # that connections from the internet cannot use the last ones.
    reserved_for_internal: int = 16
    # A response the client has not taken any of for this long is abandoned (the write side has been blocked
    # all that time; unblocking takes the client reading about 48 KiB). Not applied to authenticated streams.
    send_stall_timeout: float = 30.0
    # At a cap: how long an unauthenticated request must have been waiting on its client (since its first byte,
    # or since its body began) before its connection may be closed to admit a new one. The grace does not
    # protect an address that holds more than half of its per-address allowance.
    stall_eviction_grace: float = 2.0
    sweep_interval: float = 1.0
    # A refused connection is counted always and logged at most this often, with how many were refused since
    # the last line: the log must not become what a flood of connections fills.
    refusal_log_interval: float = 10.0

    def per_address_cap(self, address: str) -> int:
        """How many connections ``address`` may have open at once."""
        if address in self.shared_addresses:
            return shared_address_share(self.max_connections, self.max_connections_per_address)
        return self.max_connections_per_address


class ConnectionGuard:
    """Counts open connections and closes the ones that outstay a deadline while no request is in progress."""

    def __init__(self, limits: Limits, *, clock: Callable[[], float] = time.monotonic) -> None:
        """Create the guard; ``run`` must be started to enforce deadlines. ``clock`` is the event loop's clock."""
        self.limits = limits
        self._clock = clock
        self._handlers: set[GuardedRequestHandler] = set()
        self._per_address: Counter[str] = Counter()
        self.refused = 0
        self._refused_unlogged = 0
        self._refusal_logged_at: float | None = None
        self.evicted = 0
        self.evicted_stalled = 0
        self.evicted_new = 0
        self.timed_out = 0

    @property
    def open_connections(self) -> int:
        """Connections currently open (after the TLS handshake)."""
        return len(self._handlers)

    def admit(self, handler: GuardedRequestHandler, address: str) -> bool:
        """Register a new connection, making room at a cap if an idle one can go; ``False`` when none can."""
        limits = self.limits
        cap = limits.per_address_cap(address)
        if self._per_address[address] >= cap and not self._make_room(address):
            self._refuse(address, "address", cap)
            return False
        total_allowed = limits.max_connections
        if not is_internal_address(address):
            total_allowed -= min(limits.reserved_for_internal, limits.max_connections - 1)
        if len(self._handlers) >= total_allowed and not self._make_room(None):
            self._refuse(address, "total", total_allowed)
            return False
        self._handlers.add(handler)
        self._per_address[address] += 1
        return True

    def _refuse(self, address: str, scope: str, cap: int) -> None:
        """Count a refused connection and say so in the log, at most once per ``refusal_log_interval``.

        ``scope`` is ``address`` (that address is at its own cap, with nothing of its own left to close) or
        ``total``. An operator who sees the Launchpad console's host here under ``address`` with the ordinary
        cap knows the entry was not told that this address is shared (ENTRY_SHARED_ADDRESSES).
        """
        self.refused += 1
        self._refused_unlogged += 1
        now = self._clock()
        if self._refusal_logged_at is not None and now - self._refusal_logged_at < self.limits.refusal_log_interval:
            return
        logger.warning(
            "connection_refused",
            extra={
                "fields": {
                    "client_ip": address,
                    "scope": scope,
                    "cap": cap,
                    "shared_address": address in self.limits.shared_addresses,
                    "refused_since_last_line": self._refused_unlogged,
                    "refused_since_start": self.refused,
                }
            },
        )
        self._refusal_logged_at = now
        self._refused_unlogged = 0

    def _make_room(self, address: str | None) -> bool:
        """Close one connection of ``address`` (or of anybody) to admit a new one; ``False`` if none may go.

        In this order: a parked connection (waiting between requests), else a stalled request, else a
        connection that has not sent the first byte of any request yet. The last kind may be a client about
        to speak - every client is silent for a moment between its handshake and its request - so it goes only
        when there is nothing else. But it does go: sparing it outright would let connections that never send
        anything, replaced before a grace runs out, hold every slot against newcomers.
        """
        return any(self._evict(address, kind) for kind in ("idle", "stalled", "new"))

    def _evict(self, address: str | None, kind: str) -> bool:
        """Close one connection of the given kind: of ``address``, or of whoever holds the most.

        ``idle``: a connection that has answered a request and is waiting for the next. ``stalled``: an
        unauthenticated request that is not completely received (or whose response is not being read) and has
        been in that state for longer than the grace period - or for any time at all if its address is a heavy
        holder. ``new``: a connection that has not sent the first byte of any request. Among the candidates
        the address holding most connections is chosen, and of its connections the one that has been waiting
        longest - so where silent connections are hoarded, the hoard's go before a single newcomer's. A
        request the entry is working on, and an authenticated one, are never candidates.
        """
        now = self._clock()
        victim: GuardedRequestHandler | None = None
        victim_rank: tuple[int, float] | None = None
        for candidate in self._handlers:
            if address is not None and candidate.address != address:
                continue
            # An address holding more than half of its allowance gets no grace of either kind.
            heavy = self._per_address[candidate.address] > max(1, self.limits.per_address_cap(candidate.address) // 2)
            if kind == "stalled":
                since = candidate.stalled_since()
                if since is not None and now - since < self.limits.stall_eviction_grace and not heavy:
                    # Within the grace, and its address is not a heavy holder: leave it alone. An address
                    # holding more than half of its allowance gets no grace - otherwise a client could keep
                    # every slot by reopening its connections just before each grace runs out.
                    since = None
            else:
                since = candidate.idle_since()
                # Its first request not here yet: this may be a client about to speak, not a parked
                # connection. It is passed over while anything parked or stalled can go instead - without
                # that a newcomer could be closed between its handshake and its request by the next
                # connection that needs a slot.
                unheard = since is not None and getattr(candidate, "awaiting_first_request", False)
                if unheard != (kind == "new"):
                    since = None
            if since is None:
                continue
            rank = (-self._per_address[candidate.address], since)
            if victim_rank is None or rank < victim_rank:
                victim, victim_rank = candidate, rank
        if victim is None:
            return False
        if kind == "stalled":
            self.evicted_stalled += 1
        elif kind == "new":
            self.evicted_new += 1
        else:
            self.evicted += 1
        logger.info(
            "connection_evicted",
            extra={"fields": {"client_ip": victim.address, "state": kind}},
        )
        # The transport reports the loss on a later loop iteration; the slot is needed now.
        self.release(victim, victim.address)
        victim.abort()
        return True

    def release(self, handler: GuardedRequestHandler, address: str) -> None:
        """Forget a closed connection."""
        if handler in self._handlers:
            self._handlers.discard(handler)
            self._per_address[address] -= 1
            if self._per_address[address] <= 0:
                del self._per_address[address]

    def sweep(self, now: float) -> None:
        """Close every waiting connection whose deadline has passed."""
        for handler in list(self._handlers):
            reason = handler.overdue(now, self.limits)
            if reason:
                self.timed_out += 1
                logger.info("connection_timed_out", extra={"fields": {"reason": reason, "client_ip": handler.address}})
                handler.abort()

    async def run(self) -> None:
        """Sweep for ever; cancel the task to stop."""
        loop = asyncio.get_running_loop()
        while True:
            await asyncio.sleep(self.limits.sweep_interval)
            self.sweep(loop.time())


class GuardedRequestHandler(RequestHandler):
    """aiohttp's HTTP protocol, registered with a ``ConnectionGuard``."""

    guard: ConnectionGuard
    address: str = ""
    _admitted: bool = False
    _waiting_since: float | None = None
    _first_byte_at: float | None = None
    _served: bool = False

    _handling: bool = False
    # Set by the route once the caller's token has been verified; cleared when the request ends.
    authenticated: bool = False
    # Set together with it when the answer is a stream to which the send deadline does not apply.
    unbounded_send: bool = False
    # Since when a route has been receiving this request's body; ``None`` before and after.
    _body_wait_began: float | None = None
    _write_blocked_since: float | None = None

    @property
    def _request_in_progress(self) -> bool:  # type: ignore[override]
        """Aiohttp's flag, kept here so that the moment a request finishes is known exactly."""
        return self._handling

    @_request_in_progress.setter
    def _request_in_progress(self, value: bool) -> None:
        if self._handling and not value:
            self._waiting_since = self._loop.time()
            self.authenticated = False
            self.unbounded_send = False
            self._body_wait_began = None
        self._handling = value

    def pause_writing(self) -> None:
        """The client is not taking the response as fast as it is produced: note since when."""
        if self._write_blocked_since is None:
            self._write_blocked_since = self._loop.time()
        super().pause_writing()

    def resume_writing(self) -> None:
        """The client has taken what was buffered."""
        self._write_blocked_since = None
        super().resume_writing()

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        """Count the connection, or refuse it with a short 503 when a cap is reached."""
        peer = transport.get_extra_info("peername")
        self.address = str(peer[0]) if peer else ""
        self._admitted = self.guard.admit(self, self.address)
        if not self._admitted:
            assert isinstance(transport, asyncio.WriteTransport)
            transport.write(_REFUSAL)
            transport.close()
            return
        self._waiting_since = self._loop.time()
        super().connection_made(transport)

    def connection_lost(self, exc: BaseException | None) -> None:
        """Forget the connection."""
        if not self._admitted:
            return
        self.guard.release(self, self.address)
        super().connection_lost(exc)

    def data_received(self, data: bytes) -> None:
        """Note when the bytes of a new request start to arrive, and when its header block is complete."""
        if not self._admitted:
            return
        if not self._request_in_progress and self._first_byte_at is None:
            self._first_byte_at = self._loop.time()
        parsed_before = self._request_count
        super().data_received(data)
        if self._request_count > parsed_before:
            # A complete request head has been parsed: the header deadline is met, the handler takes over.
            self._first_byte_at = None
            self._waiting_since = None
            self._served = True

    def overdue(self, now: float, limits: Limits) -> str | None:
        """Why this connection should be closed now, or ``None``. Never while a request is being handled."""
        if self._request_in_progress:
            self._waiting_since = None
            blocked = self._write_blocked_since
            if blocked is not None and not self.unbounded_send and now - blocked > limits.send_stall_timeout:
                return "response not read"
            return None
        if self._first_byte_at is not None:
            return "request headers incomplete" if now - self._first_byte_at > limits.header_timeout else None
        if self._waiting_since is None:
            self._waiting_since = now  # the previous request has just finished
            return None
        allowed = limits.keepalive_timeout if self._served else limits.header_timeout
        return "idle" if now - self._waiting_since > allowed else None

    @property
    def awaiting_first_request(self) -> bool:
        """Whether this connection has not received the first byte of any request yet."""
        return not self._served and self._first_byte_at is None and not self._request_in_progress

    def idle_since(self) -> float | None:
        """Since when this connection has been waiting for a request with nothing received, or ``None`` if busy."""
        if self._request_in_progress or self._first_byte_at is not None:
            return None
        if self._messages:
            # A request has arrived whole and is waiting for its handler to start (the next turn of the event
            # loop): this connection is about to be worked on. Without this it would look parked for that
            # moment - it has "been served" as soon as its head is parsed - and a connection that needs a slot
            # just then would close it, request and all, with an empty answer.
            return None
        transport = self.transport
        if transport is not None and (transport.is_closing() or transport.get_write_buffer_size() > 0):
            # Its answer is still on the way out, or it is closing by itself: closing it now would cut an
            # answer short, and its slot is about to come back anyway.
            return None
        return self._waiting_since if self._waiting_since is not None else self._loop.time()

    def stalled_since(self) -> float | None:
        """Since when an unauthenticated request on this connection has been waiting for its client, else ``None``.

        Waiting for the client means: the response is not being read, or the request has not been received
        completely - its head, or its body. The time is when that wait BEGAN (the first byte of the request,
        the start of the body), not when the last byte arrived: a client that keeps a request open by sending a
        byte now and then is waiting just as long as one that sends nothing, and at a cap it must not be able
        to buy immunity with a trickle. A request the entry is still working on is not waiting for the client.
        """
        if self.authenticated:
            return None
        if self._write_blocked_since is not None:
            return self._write_blocked_since
        if self._first_byte_at is not None:
            return self._first_byte_at
        if self._request_in_progress and self._body_wait_began is not None:
            return self._body_wait_began
        return None

    def abort(self) -> None:
        """Close the connection at once."""
        if self.transport is not None:
            self.transport.abort()


def mark_authenticated(request: web.Request, *, streamed_answer: bool = True) -> None:
    """Tell the listener that this request's caller has been verified: its connection is never evicted.

    ``streamed_answer``: the answer is a stream that may be silent, or unread, for minutes (an AgentCore
    answer), so the send deadline does not apply either. An ordinary answer - an API response, a download - has
    no such periods: its send deadline stays, which cuts a reader that takes nothing at all for that long and
    never a reader that is slow but alive.
    """
    protocol = request.protocol
    if isinstance(protocol, GuardedRequestHandler):
        protocol.authenticated = True
        protocol.unbounded_send = streamed_answer


def mark_body_incomplete(request: web.Request, incomplete: bool) -> None:
    """Tell the listener that a route has started (``True``) or finished (``False``) receiving the body."""
    protocol = request.protocol
    if isinstance(protocol, GuardedRequestHandler):
        if not incomplete:
            protocol._body_wait_began = None  # noqa: SLF001
        elif protocol._body_wait_began is None:  # noqa: SLF001
            protocol._body_wait_began = asyncio.get_running_loop().time()  # noqa: SLF001


def listening_socket(host: str, port: int) -> socket.socket:
    """A listening socket whose accepted connections inherit TCP keep-alive settings (Linux)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    for option, value in (
        ("TCP_KEEPIDLE", _TCP_KEEPALIVE_IDLE_SECONDS),
        ("TCP_KEEPINTVL", _TCP_KEEPALIVE_INTERVAL_SECONDS),
        ("TCP_KEEPCNT", _TCP_KEEPALIVE_PROBES),
    ):
        if hasattr(socket, option):
            sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, option), value)
    sock.bind((host, port))
    sock.listen(1024)
    sock.setblocking(False)
    return sock


class Listener:
    """A started listener: the asyncio server, the guard and its sweeper."""

    def __init__(self, server: asyncio.Server, guard: ConnectionGuard, sweeper: asyncio.Task[None]) -> None:
        """Bundle the parts so they can be stopped together."""
        self.server = server
        self.guard = guard
        self._sweeper = sweeper

    async def close(self) -> None:
        """Stop accepting connections and stop the sweeper."""
        self._sweeper.cancel()
        self.server.close()
        await asyncio.gather(self._sweeper, return_exceptions=True)


async def start_listener(
    runner: web.AppRunner,
    sock: socket.socket,
    *,
    ssl_context: ssl.SSLContext | None,
    limits: Limits,
) -> Listener:
    """Serve ``runner``'s application on ``sock`` with the guard in place. ``runner.setup()`` must have run."""
    loop = asyncio.get_running_loop()
    server = runner.server
    if server is None:
        raise RuntimeError("runner.setup() has not been called")
    guard = ConnectionGuard(limits, clock=loop.time)
    # aiohttp builds its protocol from these arguments (web_server.Server.__call__); the guard needs its own
    # protocol class, so it is built here with the same arguments.
    handler_kwargs = dict(server._kwargs)  # noqa: SLF001

    def protocol_factory() -> GuardedRequestHandler:
        handler = GuardedRequestHandler(server, loop=loop, **handler_kwargs)
        handler.guard = guard
        return handler

    asyncio_server = await loop.create_server(
        protocol_factory,
        sock=sock,
        ssl=ssl_context,
        ssl_handshake_timeout=limits.tls_handshake_timeout if ssl_context is not None else None,
    )
    return Listener(asyncio_server, guard, asyncio.create_task(guard.run()))
