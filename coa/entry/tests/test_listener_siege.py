"""Clients that try to hold every connection slot without credentials, and the bystander who must still get in.

Each scenario fills the share of the connection cap that the internet may
use and keeps it filled in a different cheap way; a bystander at an uninvolved address and the load balancer's
health check then ask for ``/healthz``. The scenarios run with the DEFAULT reserve for callers inside the VPC,
and only 127.0.0.1 counts as inside it (other loopback addresses play internet clients), which is how a
deployment looks to the entry: public callers on one side, the health check on the other.

In the unit suite the caps are scaled down. ``COA_ENTRY_FULL_SCALE=1`` runs every scenario against the default
caps (2000 connections, 50 per address, 16 reserved) under TLS, 40 addresses x 50 connections.

What the timing here assumes. Clients, the entry and the fakes share one event loop, so a loaded host slows all
of them together; nothing below is an expectation of how fast the entry is.

- The slots count as taken once the entry has admitted the connections, which can be later than the clients'
  ``connect`` returning: the count is waited for (up to 5 s) rather than read after a fixed pause.
- The first probe comes 2.5 s after the slots are taken: the eviction grace (2 s, the entry's own clock) must be
  over, or a stalled request is rightly not evicted yet and the bystander rightly refused. If the loop stalls
  the pause only gets longer, never shorter.
- A probe waits 5 s for its answer. A probe that is refused, closed or unanswered is the failure these tests
  exist to catch (an honest client turned away), so it is not retried and the assertion is "every probe".
- The senders' intervals (0.5 s, 1 s) only need to stay below the deadline each scenario is dodging (15 s body
  idle, 10 s header); a late tick makes the hoarder weaker, not stronger.

An intermittent failure of ``body_one_byte_a_second`` is not host load by default: a just-connected bystander
evicted as "idle" by a reconnecting hoarder fails it the same way (the rule against that is held by
``test_a_client_that_has_just_connected_is_not_the_idle_connection_that_makes_room`` in test_listener.py).
"""

from __future__ import annotations

import asyncio
import os
import ssl
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import pytest
from coa_entry.server import ConnectionGuard, Limits

from .conftest import World, WorldFactory

FULL_SCALE = os.environ.get("COA_ENTRY_FULL_SCALE") == "1"
BIG = b"\0" * (32 * 1024 * 1024)  # far more than socket buffers hold
BYSTANDER = "127.0.2.1"
HEALTH_CHECK = "127.0.0.1"
DEFAULT_RESERVE = Limits().reserved_for_internal

Connection = tuple[asyncio.StreamReader, asyncio.StreamWriter]


@pytest.fixture(autouse=True)
def only_one_loopback_address_is_inside_the_vpc(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("coa_entry.server.is_internal_address", lambda address: address == HEALTH_CHECK)


@dataclass
class Siege:
    """The entry under one scenario: who connects how, and what the two observers got."""

    world: World
    addresses: int
    per_address: int
    trust: ssl.SSLContext | None
    held: list[Connection] = field(default_factory=list)
    bystander: list[bytes] = field(default_factory=list)
    health_check: list[bytes] = field(default_factory=list)

    @property
    def guard(self) -> ConnectionGuard:
        return self.world.listener.guard

    async def connect(self, source: str) -> Connection:
        return await asyncio.open_connection("127.0.0.1", self.world.port, local_addr=(source, 0), ssl=self.trust)

    async def occupy(self, first_bytes: bytes) -> None:
        """``addresses`` x ``per_address`` connections, each having sent ``first_bytes``; nothing is read."""
        for index in range(self.addresses):
            for _ in range(self.per_address):
                try:
                    reader, writer = await self.connect(f"127.0.1.{index + 1}")
                except (ConnectionError, ssl.SSLError):
                    continue
                writer.write(first_bytes)
                self.held.append((reader, writer))

    async def keep_sending(self, interval: float, more: bytes, reopen_with: bytes) -> None:
        """Every ``interval`` s send ``more`` on each connection; a connection the entry closed is reopened."""
        while True:
            await asyncio.sleep(interval)
            for position, (reader, writer) in enumerate(self.held):
                if writer.is_closing() or reader.at_eof():
                    source = f"127.0.1.{position // self.per_address + 1}"
                    writer.close()
                    try:
                        reader, writer = await self.connect(source)
                    except (ConnectionError, ssl.SSLError, OSError):
                        continue
                    writer.write(reopen_with)
                    self.held[position] = (reader, writer)
                else:
                    writer.write(more)

    async def ask(self, source: str) -> bytes:
        """The status line a new connection from ``source`` gets for ``GET /healthz``."""
        try:
            reader, writer = await self.connect(source)
        except (ConnectionError, ssl.SSLError, OSError):
            return b"connection failed"
        try:
            writer.write(b"GET /healthz HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
            await writer.drain()
            return (await asyncio.wait_for(reader.read(), timeout=5)).split(b"\r\n", 1)[0]
        except (ConnectionError, TimeoutError):
            return b"no answer"
        finally:
            writer.close()

    async def observe(self, settle: float, probes: int, over: float) -> None:
        await asyncio.sleep(settle)
        for _ in range(probes):
            self.bystander.append(await self.ask(BYSTANDER))
            self.health_check.append(await self.ask(HEALTH_CHECK))
            await asyncio.sleep(over / probes)

    async def filled(self, expected: int) -> int:
        """How many connections the entry holds once the siege is laid (waits for it to have admitted them)."""
        loop = asyncio.get_running_loop()
        give_up = loop.time() + 5.0
        await asyncio.sleep(0.5)
        while self.guard.open_connections < expected and loop.time() < give_up:
            await asyncio.sleep(0.05)
        return self.guard.open_connections

    def release(self) -> None:
        for _, writer in self.held:
            writer.close()


async def lay_siege(make_world: WorldFactory, *, env: dict[str, str] | None = None, site: bool = False) -> Siege:
    if FULL_SCALE:
        addresses, per_address, caps = 40, 50, {}  # the default caps, TLS as in a deployment
    else:
        addresses, per_address = 6, 4
        # The public share (total minus the default reserve) is exactly what the six addresses can take.
        caps = {
            "ENTRY_MAX_CONNECTIONS": str(addresses * per_address + DEFAULT_RESERVE),
            "ENTRY_MAX_CONNECTIONS_PER_ADDRESS": str(per_address),
        }
    world = await make_world(
        env={**caps, **(env or {})},
        guarded=True,
        tls=FULL_SCALE,
        site={"index.html": b"<html>app</html>", "downloads/big.bin": BIG} if site else None,
    )
    trust = None
    if world.ca_pem is not None:
        trust = ssl.create_default_context(cadata=world.ca_pem)
        trust.check_hostname = False
    assert world.listener.guard.limits.reserved_for_internal == DEFAULT_RESERVE
    return Siege(world, addresses, per_address, trust)


HEAD = b"GET /healthz HTTP/1.1\r\nHost: x\r\nX-Filler: "
CHUNKED_POST = (
    b"POST /idp/realms/platform/protocol/openid-connect/token HTTP/1.1\r\nHost: x\r\n"
    b"Content-Type: application/x-www-form-urlencoded\r\nTransfer-Encoding: chunked\r\n\r\n"
)
CHUNK_300 = b"12c\r\n" + b"a" * 300 + b"\r\n"


async def unread_file(siege: Siege) -> None:
    """A large static file is requested and never read."""
    await siege.occupy(b"GET /downloads/big.bin HTTP/1.1\r\nHost: x\r\n\r\n")


async def body_sent_once_then_silence(siege: Siege) -> None:
    """A chunked body that sends one byte and stops."""
    await siege.occupy(CHUNKED_POST + b"1\r\na\r\n")


async def headers_one_byte_a_second(siege: Siege) -> asyncio.Task[None]:
    """A request head that never completes but receives a byte every second - more often than the
    eviction grace, and reopened whenever the header deadline closes it."""
    await siege.occupy(HEAD)
    return asyncio.create_task(siege.keep_sending(1.0, b"a", HEAD))


async def body_at_600_bytes_a_second(siege: Siege) -> asyncio.Task[None]:
    """A chunked body to a public route at 600 B/s - above the minimum rate, so no deadline but the
    120 s total ends it."""
    await siege.occupy(CHUNKED_POST + CHUNK_300)
    return asyncio.create_task(siege.keep_sending(0.5, CHUNK_300, CHUNKED_POST + CHUNK_300))


async def body_one_byte_a_second(siege: Siege) -> asyncio.Task[None]:
    """A chunked body at one byte per second, reopened whenever the rate rule closes it."""
    await siege.occupy(CHUNKED_POST + b"1\r\na\r\n")
    return asyncio.create_task(siege.keep_sending(1.0, b"1\r\na\r\n", CHUNKED_POST + b"1\r\na\r\n"))


SCENARIOS: list[Callable[[Siege], Awaitable[asyncio.Task[None] | None]]] = [
    unread_file,
    body_sent_once_then_silence,
    headers_one_byte_a_second,
    body_at_600_bytes_a_second,
    body_one_byte_a_second,
]


@pytest.mark.parametrize("scenario", SCENARIOS, ids=[scenario.__name__ for scenario in SCENARIOS])
async def test_a_bystander_and_the_health_check_are_served_while_every_public_slot_is_held(
    make_world: WorldFactory, scenario: Callable[[Siege], Awaitable[asyncio.Task[None] | None]]
) -> None:
    siege = await lay_siege(make_world, site=scenario is unread_file)
    guard = siege.guard
    public_share = guard.limits.max_connections - DEFAULT_RESERVE
    sender = await scenario(siege)
    try:
        filled = await siege.filled(public_share)
        # Longer than the eviction grace (2 s) before the first probe; then six probes of each observer.
        await siege.observe(settle=2.5, probes=6, over=30.0 if FULL_SCALE else 4.0)
    finally:
        if sender is not None:
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
        siege.release()
    if FULL_SCALE:
        print(
            f"\n{scenario.__name__}: tls={siege.trust is not None} attempted={siege.addresses * siege.per_address} "
            f"filled={filled}/{public_share} bystander={siege.bystander.count(b'HTTP/1.1 200 OK')}/6 "
            f"health_check={siege.health_check.count(b'HTTP/1.1 200 OK')}/6 evicted_stalled={guard.evicted_stalled} "
            f"evicted_idle={guard.evicted} timed_out={guard.timed_out} refused={guard.refused}"
        )
    assert filled == public_share  # the siege did take every slot the internet may use
    assert siege.bystander == [b"HTTP/1.1 200 OK"] * 6
    assert siege.health_check == [b"HTTP/1.1 200 OK"] * 6
    assert guard.evicted_stalled >= 1


async def test_a_single_honest_slow_upload_survives_while_the_hoarders_make_room(make_world: WorldFactory) -> None:
    """Eviction of incompletely received requests must not hit the one client that is simply uploading: the
    address holding most connections goes first, and the uploader's address holds one."""
    siege = await lay_siege(make_world)
    guard = siege.guard
    sender = await body_at_600_bytes_a_second(siege)
    # The public share is full of hoarders; the uploader takes the place of one of them and starts sending.
    siege.held.pop()[1].close()
    await asyncio.sleep(0.2)
    reader, writer = await siege.connect("127.0.9.1")
    size = 24_000
    writer.write(
        b"POST /api/namespaces/ns-1/import HTTP/1.1\r\nHost: x\r\nContent-Type: application/octet-stream\r\n"
        + f"Content-Length: {size}\r\nConnection: close\r\n\r\n".encode()
    )

    async def upload() -> bytes:
        for _ in range(12):  # 2 kB every 0.5 s: six seconds, three times the eviction grace
            writer.write(b"u" * 2000)
            await writer.drain()
            await asyncio.sleep(0.5)
        return await asyncio.wait_for(reader.read(), timeout=10)

    uploading = asyncio.create_task(upload())
    try:
        await siege.observe(settle=2.5, probes=6, over=3.0)
        answer = await uploading
    finally:
        sender.cancel()
        await asyncio.gather(sender, return_exceptions=True)
        siege.release()
        writer.close()
    assert answer.startswith(b"HTTP/1.1 200 "), "the honest upload was closed to make room"
    (received,) = [sent for sent in siege.world.api.requests if sent.raw_path.endswith("/import")]
    assert len(received.body) == size
    assert siege.bystander == [b"HTTP/1.1 200 OK"] * 6
    assert guard.evicted_stalled >= 6  # room was made six times, each time by a hoarder


# ── The two ways a slot can be lost between a client's handshake and its first request ──────────────────────


async def _ask_after(siege: Siege, source: str, pause: float) -> bytes:
    """Connect, wait ``pause`` as a real client does between handshake and request, then ask for /healthz."""
    try:
        reader, writer = await siege.connect(source)
    except (ConnectionError, ssl.SSLError, OSError):
        return b"connection failed"
    try:
        await asyncio.sleep(pause)
        writer.write(b"GET /healthz HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        await writer.drain()
        return (await asyncio.wait_for(reader.read(), timeout=5)).split(b"\r\n", 1)[0] or b"closed before the answer"
    except (ConnectionError, TimeoutError):
        return b"no answer"
    finally:
        writer.close()


NEWCOMER_TRIES = 12
# At the default caps these two scenarios need about a thousand TLS handshakes a second; with clients, entry
# and fakes on one event loop the clients cannot keep that up and the scenario is not reached (the newcomer's
# own pause stretches past any bound). Full scale needs the entry as its own process and the clients in
# eight to twelve more.
FULL_SCALE_NEEDS_PROCESSES = "full scale needs the clients in their own processes (see the node's report)"


@pytest.mark.parametrize("pause", [0.05, 0.3])
async def test_a_newcomer_is_not_closed_between_handshake_and_request_by_a_holder_that_reopens(
    make_world: WorldFactory, pause: float
) -> None:
    """Every public slot is held by stalled uploads of addresses at their cap, each reopened the moment the
    entry closes it. A newcomer's connection is silent for a moment before its request arrives; if that made
    it the "idle" connection, the reopening holder would take its slot (then 2 are served of 40)."""
    if FULL_SCALE:
        pytest.skip(FULL_SCALE_NEEDS_PROCESSES)
    siege = await lay_siege(make_world)
    await siege.occupy(CHUNKED_POST + b"1\r\na\r\n")
    stop = False

    async def reopen_at_once(position: int) -> None:
        source = f"127.0.1.{position // siege.per_address + 1}"
        reader, writer = siege.held[position]
        while not stop:
            await asyncio.sleep(0.05)
            if writer.is_closing() or reader.at_eof():
                writer.close()
                try:
                    reader, writer = await siege.connect(source)
                except (ConnectionError, ssl.SSLError, OSError):
                    continue
                siege.held[position] = (reader, writer)
                writer.write(CHUNKED_POST + b"1\r\na\r\n")
            else:
                writer.write(b"1\r\na\r\n")  # the upload keeps moving, a byte at a time

    holders = [asyncio.create_task(reopen_at_once(position)) for position in range(len(siege.held))]
    try:
        await asyncio.sleep(2.5)  # past the grace: the holders' requests are evictable, and are being reopened
        answers = []
        for attempt in range(NEWCOMER_TRIES):
            answers.append(await _ask_after(siege, f"127.0.2.{1 + attempt % 5}", pause))
            await asyncio.sleep(0.05)
    finally:
        stop = True
        await asyncio.gather(*holders, return_exceptions=True)
        siege.release()
    assert answers == [b"HTTP/1.1 200 OK"] * NEWCOMER_TRIES
    assert siege.guard.evicted_stalled >= NEWCOMER_TRIES


@pytest.mark.parametrize("oversubscribed", [False, True], ids=["exactly the slots", "more attempts than slots"])
async def test_connections_that_never_send_a_request_cannot_hold_every_slot_against_a_bystander(
    make_world: WorldFactory, oversubscribed: bool
) -> None:
    """Addresses each within half their allowance open connections, send nothing and replace them before the
    eviction grace (2 s) runs out. If a silent new connection could not be closed during its grace they would
    hold every public slot without a byte of a request, and the bystander would be refused."""
    if FULL_SCALE:
        pytest.skip(FULL_SCALE_NEEDS_PROCESSES)
    siege = await lay_siege(make_world)
    guard = siege.guard
    half = siege.per_address // 2
    public_share = guard.limits.max_connections - DEFAULT_RESERVE
    addresses = public_share // half * (3 if oversubscribed else 2) // 2
    stop = False
    opened = 0

    async def hoard(source: str, offset: float) -> None:
        nonlocal opened
        await asyncio.sleep(offset)
        while not stop:
            try:
                reader, writer = await siege.connect(source)
            except (ConnectionError, ssl.SSLError, OSError):
                await asyncio.sleep(0.02)
                continue
            opened += 1
            try:
                # Kept for 1.5 s - inside the grace - unless the entry refuses or closes it first.
                await asyncio.wait_for(reader.read(1), timeout=1.5)
                await asyncio.sleep(0.02)  # refused or closed: try again at once
            except TimeoutError:
                pass
            except ConnectionError:
                await asyncio.sleep(0.02)
            finally:
                writer.close()

    hoarders = [
        asyncio.create_task(hoard(f"127.0.1.{address + 1}", 1.5 * (address * half + index) / (addresses * half)))
        for address in range(addresses)
        for index in range(half)
    ]
    try:
        await asyncio.sleep(3.0)
        filled = guard.open_connections
        loop = asyncio.get_running_loop()
        began = loop.time()
        answers = []
        while loop.time() - began < 5.0:
            answers.append(await siege.ask(BYSTANDER))
            await asyncio.sleep(0.2)
    finally:
        stop = True
        for hoarder in hoarders:
            hoarder.cancel()
        await asyncio.gather(*hoarders, return_exceptions=True)
    assert filled >= public_share - 1  # the hoard did hold the public share
    assert answers == [b"HTTP/1.1 200 OK"] * len(answers)
    assert guard.evicted_new >= 1  # room was made by a silent new connection, not found by luck


def test_a_trickling_request_is_stalled_from_when_its_wait_began_not_from_its_last_byte() -> None:
    """The unit behind the scenarios: ``stalled_since`` of the real protocol class."""
    from unittest.mock import MagicMock

    from coa_entry.server import GuardedRequestHandler

    clock = [100.0]
    handler = GuardedRequestHandler.__new__(GuardedRequestHandler)
    handler._loop = MagicMock(time=lambda: clock[0])  # noqa: SLF001
    handler._first_byte_at = 100.0  # noqa: SLF001  the first byte of a request head arrived at t=100
    for now in (101.0, 102.0, 103.0, 109.0):  # ...and bytes keep arriving; none of that moves the mark
        clock[0] = now
        assert handler.stalled_since() == 100.0

    handler._first_byte_at = None  # noqa: SLF001  head complete, a route starts receiving the body at t=110
    handler._handling = True  # noqa: SLF001
    assert handler.stalled_since() is None  # the entry is working on the request
    handler._body_wait_began = 110.0  # noqa: SLF001
    clock[0] = 150.0
    assert handler.stalled_since() == 110.0
    handler.authenticated = True
    assert handler.stalled_since() is None  # a verified user's request is never a candidate
    handler.authenticated = False
    handler._body_wait_began = None  # noqa: SLF001  body complete: waiting for the upstream now
    assert handler.stalled_since() is None


def test_a_connection_whose_answer_is_still_going_out_is_not_idle() -> None:
    """Closing it to make room would cut the answer short (with the entry saturated, a bystander's
    answered request is lost between the answer and the close). Its slot comes back by itself."""
    from unittest.mock import MagicMock

    from coa_entry.server import GuardedRequestHandler

    handler = GuardedRequestHandler.__new__(GuardedRequestHandler)
    handler._loop = MagicMock(time=lambda: 100.0)  # noqa: SLF001
    handler._waiting_since = 99.0  # noqa: SLF001
    handler._messages = []  # noqa: SLF001  no request waiting for the handler
    handler.transport = MagicMock()
    handler.transport.is_closing.return_value = False
    handler.transport.get_write_buffer_size.return_value = 0
    assert handler.idle_since() == 99.0
    handler.transport.get_write_buffer_size.return_value = 17
    assert handler.idle_since() is None
    handler.transport.get_write_buffer_size.return_value = 0
    handler.transport.is_closing.return_value = True
    assert handler.idle_since() is None
    handler.transport = None  # already gone: the guard forgets it on its own
    assert handler.idle_since() == 99.0


def test_a_connection_whose_request_has_arrived_and_awaits_its_handler_is_not_idle() -> None:
    """Between the moment a request's head is parsed and the moment its handler starts - one turn of the
    event loop - the connection has no request "in progress" and has already been counted as served. Taken
    for a parked keep-alive connection, the first kind to be closed at a cap, it would lose a bystander's
    request with an empty answer (the siege of connections that never send a request makes room many times
    a second, so on a loaded host the one turn is hit).

    That the gap is this one turn and no more relies on Python 3.12 or later: when the HTTP library takes the
    request off its queue it starts the handler's task eagerly, so "request in progress" is set in the same
    step. On 3.11 the task would start a turn later, with the queue already empty - the same gap again. The
    image installs python3.12 (entry/Dockerfile)."""
    from collections import deque
    from unittest.mock import MagicMock

    from coa_entry.server import GuardedRequestHandler

    handler = GuardedRequestHandler.__new__(GuardedRequestHandler)
    handler._loop = MagicMock(time=lambda: 100.0)  # noqa: SLF001
    handler.transport = MagicMock()
    handler.transport.is_closing.return_value = False
    handler.transport.get_write_buffer_size.return_value = 0
    handler._messages = deque()  # noqa: SLF001
    handler._served = True  # noqa: SLF001  set when the head was parsed
    handler._waiting_since = None  # noqa: SLF001
    assert handler.idle_since() == 100.0 and not handler.awaiting_first_request  # parked: may be closed first
    handler._messages.append((MagicMock(), MagicMock()))  # noqa: SLF001  parsed, the handler has not started
    assert handler.idle_since() is None  # not a candidate of any kind
    assert handler.stalled_since() is None and not handler.awaiting_first_request
    handler._messages.clear()  # noqa: SLF001  the handler took it
    handler._handling = True  # noqa: SLF001
    assert handler.idle_since() is None


async def test_the_body_wait_is_dated_once_however_often_a_route_reports_it() -> None:
    from types import SimpleNamespace

    from coa_entry.server import GuardedRequestHandler, mark_body_incomplete

    handler = GuardedRequestHandler.__new__(GuardedRequestHandler)
    request = SimpleNamespace(protocol=handler)
    mark_body_incomplete(request, True)  # type: ignore[arg-type]
    began = handler._body_wait_began  # noqa: SLF001
    assert began is not None
    await asyncio.sleep(0.05)
    mark_body_incomplete(request, True)  # type: ignore[arg-type]
    assert handler._body_wait_began == began  # noqa: SLF001  a later report does not move the start
    mark_body_incomplete(request, False)  # type: ignore[arg-type]
    assert handler._body_wait_began is None  # noqa: SLF001
    mark_body_incomplete(SimpleNamespace(protocol=object()), True)  # type: ignore[arg-type]  another listener: ignored
