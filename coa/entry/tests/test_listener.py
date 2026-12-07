"""The production listener (server.py): slow and idle connections are closed, connections are capped, and none
of that touches a response that is being streamed."""

from __future__ import annotations

import asyncio
import ssl
import time

import aiohttp
import pytest
from coa_entry.server import ConnectionGuard, Limits, listening_socket, start_listener

from .certs import make_ca_and_leaf
from .conftest import World, WorldFactory
from .fakes import SigningKey, make_token

FAST = {
    "ENTRY_HEADER_TIMEOUT_SECONDS": "1",
    "ENTRY_KEEPALIVE_TIMEOUT_SECONDS": "2",
    "ENTRY_BODY_IDLE_TIMEOUT_SECONDS": "1",
    "ENTRY_BODY_TIMEOUT_SECONDS": "3",
}


async def closed_within(reader: asyncio.StreamReader, seconds: float) -> tuple[bool, bytes]:
    """Whether the peer closed the connection within ``seconds``, and what it sent first."""
    try:
        data = await asyncio.wait_for(reader.read(), timeout=seconds)
    except TimeoutError:
        return False, b""
    except ConnectionError:
        return True, b""
    return True, data


@pytest.fixture
async def guarded(make_world: WorldFactory) -> World:
    world = await make_world(env=FAST, guarded=True, site={"index.html": b"<html>app</html>"})
    world.listener.guard.limits = Limits(
        tls_handshake_timeout=1, header_timeout=1, keepalive_timeout=2, sweep_interval=0.1
    )
    return world


async def test_a_connection_that_sends_nothing_is_closed(guarded: World) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", guarded.port)
    started = time.monotonic()
    closed, data = await closed_within(reader, 5)
    assert closed and data == b"" and 0.9 < time.monotonic() - started < 3
    writer.close()


async def test_a_connection_that_never_sent_a_request_gets_the_short_deadline_not_the_keep_alive_one(
    make_world: WorldFactory,
) -> None:
    world = await make_world(
        env={"ENTRY_HEADER_TIMEOUT_SECONDS": "1", "ENTRY_KEEPALIVE_TIMEOUT_SECONDS": "30"}, guarded=True
    )
    world.listener.guard.limits = Limits(header_timeout=1, keepalive_timeout=30, sweep_interval=0.1)
    reader, writer = await asyncio.open_connection("127.0.0.1", world.port)
    closed, data = await closed_within(reader, 5)
    assert closed and data == b""
    writer.close()


async def test_partial_request_headers_are_not_waited_for_indefinitely(guarded: World) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", guarded.port)
    writer.write(b"GET / HTTP/1.1\r\nHost: x\r\nX-Slow: ")
    await writer.drain()
    started = time.monotonic()
    # A trickle of header bytes does not extend the deadline: it runs from the first byte.
    for _ in range(4):
        await asyncio.sleep(0.4)
        try:
            writer.write(b"a")
            await writer.drain()
        except ConnectionError:
            break
    closed, _ = await closed_within(reader, 3)
    assert closed and time.monotonic() - started < 4
    writer.close()


async def test_a_stalled_request_body_gets_408_and_the_connection_is_closed(guarded: World) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", guarded.port)
    writer.write(
        b"POST /idp/realms/platform/protocol/openid-connect/token HTTP/1.1\r\nHost: x\r\n"
        b"Transfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n"
    )
    await writer.drain()
    closed, data = await closed_within(reader, 5)
    assert closed and data.startswith(b"HTTP/1.1 408 ")
    assert guarded.idp.requests == []
    writer.close()


async def test_a_trickled_body_cannot_outlast_the_total_deadline(guarded: World) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", guarded.port)
    writer.write(b"POST /api/upload HTTP/1.1\r\nHost: x\r\nContent-Length: 1000\r\n\r\n")
    started = time.monotonic()

    async def trickle() -> None:
        for _ in range(40):  # one byte every 0.3 s stays inside the idle limit
            try:
                writer.write(b"x")
                await writer.drain()
            except ConnectionError:
                return
            await asyncio.sleep(0.3)

    task = asyncio.create_task(trickle())
    closed, data = await closed_within(reader, 8)
    task.cancel()
    assert closed and time.monotonic() - started < 6
    assert b" 408 " in data.split(b"\r\n", 1)[0] or data == b""
    writer.close()


async def test_keep_alive_connections_are_closed_after_the_idle_limit_not_before(guarded: World) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", guarded.port)
    for _ in range(2):  # the connection is reusable
        writer.write(b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n")
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=3)
        assert head.startswith(b"HTTP/1.1 200 ")
        await reader.readexactly(int(head.split(b"Content-Length: ")[1].split(b"\r\n")[0]))
        await asyncio.sleep(0.5)
    still_open, _ = await closed_within(reader, 1.0)
    assert not still_open  # longer than the first-request limit, shorter than the keep-alive limit
    closed, _ = await closed_within(reader, 4)
    assert closed
    writer.close()


async def test_a_long_streamed_answer_is_not_cut_by_the_read_deadlines(guarded: World, signing_key: SigningKey) -> None:
    async with (
        aiohttp.ClientSession() as session,
        session.post(
            f"{guarded.base}/agentcore/serve/",
            json={"mode": "gated"},
            headers={"Authorization": f"Bearer {make_token(signing_key)}"},
        ) as response,
    ):
        assert response.status == 200
        await asyncio.wait_for(response.content.readuntil(b"\n\n"), timeout=5)
        # Silent for longer than the header, keep-alive and body deadlines together.
        await asyncio.sleep(4)
        guarded.agentcore.gate.set()
        rest = await asyncio.wait_for(response.content.read(), timeout=5)
        assert rest.endswith(b'data: {"type": "done"}\n\n')


async def connect_from(source: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """A connection to the entry whose source address is ``source`` (any 127/8 address works on Linux)."""
    return await asyncio.open_connection("127.0.0.1", port, local_addr=(source, 0))


async def healthz(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> bytes:
    """One keep-alive ``GET /healthz`` on an open connection; returns the status line."""
    writer.write(b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n")
    await writer.drain()
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=3)
    await reader.readexactly(int(head.split(b"Content-Length: ")[1].split(b"\r\n")[0]))
    return head.split(b"\r\n", 1)[0]


async def fresh_healthz(source: str, port: int) -> bytes:
    """What a new connection from ``source`` gets for ``GET /healthz``: the status line."""
    reader, writer = await connect_from(source, port)
    try:
        writer.write(b"GET /healthz HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        await writer.drain()
        return (await asyncio.wait_for(reader.read(), timeout=3)).split(b"\r\n", 1)[0]
    except ConnectionError:
        return b"connection reset"
    finally:
        writer.close()


SMALL = {
    "ENTRY_MAX_CONNECTIONS": "10",
    "ENTRY_MAX_CONNECTIONS_PER_ADDRESS": "1",
    "ENTRY_RESERVED_INTERNAL_CONNECTIONS": "0",
}


async def test_at_the_cap_the_longest_idle_connection_makes_room_for_a_new_one(make_world: WorldFactory) -> None:
    world = await make_world(env=SMALL, guarded=True)
    guard = world.listener.guard
    held = []
    for index in range(10):
        connection = await connect_from(f"127.0.1.{index + 1}", world.port)
        assert await healthz(*connection) == b"HTTP/1.1 200 OK"
        held.append(connection)
        await asyncio.sleep(0.02)
    await asyncio.sleep(0.3)  # one sweep: every held connection is now recorded as waiting
    assert guard.open_connections == 10

    assert await fresh_healthz("127.0.2.1", world.port) == b"HTTP/1.1 200 OK"
    assert (guard.evicted, guard.refused) == (1, 0)
    closed, _ = await closed_within(held[0][0], 2)
    assert closed  # the one that had been silent longest
    for reader, writer in held[1:]:  # the others are untouched and still usable
        assert await healthz(reader, writer) == b"HTTP/1.1 200 OK"
        writer.close()


async def test_a_new_connection_is_refused_only_when_every_connection_is_busy(make_world: WorldFactory) -> None:
    world = await make_world(env=SMALL, guarded=True)
    guard = world.listener.guard
    busy = []
    for index in range(10):
        reader, writer = await connect_from(f"127.0.1.{index + 1}", world.port)
        writer.write(b"GET /healthz HTTP/1.1\r\nHost: x\r\n")  # a request that is still arriving
        await writer.drain()
        busy.append((reader, writer))
    await asyncio.sleep(0.2)

    reader, writer = await connect_from("127.0.2.1", world.port)
    closed, data = await closed_within(reader, 3)
    assert closed and data.startswith(b"HTTP/1.1 503 ") and b"Too many connections" in data
    writer.close()
    assert (guard.evicted, guard.refused, guard.open_connections) == (0, 1, 10)

    # One of them completes its request and goes idle: now there is somebody who can make room.
    busy[3][1].write(b"\r\n")
    assert (await asyncio.wait_for(busy[3][0].readuntil(b"\r\n\r\n"), timeout=3)).startswith(b"HTTP/1.1 200 ")
    assert await fresh_healthz("127.0.2.1", world.port) == b"HTTP/1.1 200 OK"
    assert (guard.evicted, guard.refused) == (1, 1)
    closed, _ = await closed_within(busy[3][0], 2)
    assert closed
    for _, held_writer in busy:
        held_writer.close()


async def test_ten_addresses_holding_every_slot_do_not_lock_out_others_or_the_health_check(
    make_world: WorldFactory,
) -> None:
    """Ten addresses fill the total with keep-alive connections and keep
    them alive with one cheap request each; an uninvolved address and the health checker must still be served."""
    world = await make_world(
        env={
            "ENTRY_MAX_CONNECTIONS": "40",
            "ENTRY_MAX_CONNECTIONS_PER_ADDRESS": "4",
            "ENTRY_RESERVED_INTERNAL_CONNECTIONS": "0",
        },
        guarded=True,
    )
    guard = world.listener.guard
    hoarded: list[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = []
    for index in range(10):
        for _ in range(4):
            hoarded.append(await connect_from(f"127.0.1.{index + 1}", world.port))
    assert guard.open_connections == 40

    async def keep_alive() -> None:
        while True:
            for reader, writer in list(hoarded):
                try:
                    await healthz(reader, writer)
                except (ConnectionError, asyncio.IncompleteReadError, TimeoutError):
                    # Evicted: a determined client simply reconnects.
                    hoarded.remove((reader, writer))
                    source = writer.get_extra_info("sockname")[0]
                    writer.close()
                    hoarded.append(await connect_from(source, world.port))
            await asyncio.sleep(0.05)

    hoarder = asyncio.create_task(keep_alive())
    try:
        answers = []
        for _ in range(8):
            answers.append(await fresh_healthz("127.0.2.1", world.port))  # an uninvolved user
            answers.append(await fresh_healthz("127.0.3.1", world.port))  # the load balancer's health check
            await asyncio.sleep(0.15)
    finally:
        hoarder.cancel()
        await asyncio.gather(hoarder, return_exceptions=True)
    assert answers == [b"HTTP/1.1 200 OK"] * 16
    assert guard.evicted >= 1 and guard.refused == 0 and guard.open_connections <= 40
    for _, writer in hoarded:
        writer.close()


class FakeConnection:
    """What the guard needs of a connection: its address, since when it is idle (``None`` = busy), since when
    its request is stalled on the client (``None`` = not stalled, or authenticated), and ``abort``."""

    def __init__(self, address: str, idle: float | None, stalled: float | None = None) -> None:
        self.address = address
        self.idle = idle
        self.stalled = stalled
        self.aborted = False

    def idle_since(self) -> float | None:
        return self.idle

    def stalled_since(self) -> float | None:
        return self.stalled

    def abort(self) -> None:
        self.aborted = True


def admit(
    guard: ConnectionGuard, address: str, idle: float | None, stalled: float | None = None
) -> FakeConnection | None:
    connection = FakeConnection(address, idle, stalled)
    return connection if guard.admit(connection, address) else None  # type: ignore[arg-type]


def test_an_address_at_its_cap_recycles_its_own_idle_connection_and_nobody_elses() -> None:
    guard = ConnectionGuard(Limits(max_connections=20, max_connections_per_address=2, reserved_for_internal=0))
    older = admit(guard, "198.51.100.7", idle=5.0)
    newer = admit(guard, "198.51.100.7", idle=9.0)
    other = admit(guard, "203.0.113.9", idle=1.0)  # idle for longer than both, but another address
    assert older and newer and other

    third = admit(guard, "198.51.100.7", idle=None)
    assert third is not None and older.aborted and not newer.aborted and not other.aborted
    assert (guard.open_connections, guard.evicted, guard.refused) == (3, 1, 0)

    newer.idle = None  # both remaining connections of the address are now in the middle of a request
    assert admit(guard, "198.51.100.7", idle=None) is None
    assert (guard.open_connections, guard.evicted, guard.refused) == (3, 1, 1)
    assert not other.aborted and admit(guard, "203.0.113.9", idle=None) is not None

    guard.release(third, third.address)  # type: ignore[arg-type]
    assert admit(guard, "198.51.100.7", idle=None) is not None


def test_at_the_total_cap_room_is_made_by_the_address_holding_most_and_its_longest_idle_connection() -> None:
    guard = ConnectionGuard(Limits(max_connections=6, max_connections_per_address=4, reserved_for_internal=0))
    hog = [admit(guard, "198.51.100.7", idle) for idle in (None, 7.0, 3.0, 8.0)]
    lone = admit(guard, "203.0.113.9", idle=1.0)  # the longest-idle connection overall, of a modest address
    pair = admit(guard, "192.0.2.4", idle=2.0)
    assert all(hog) and lone and pair

    assert admit(guard, "192.0.2.99", idle=None) is not None
    assert [bool(c and c.aborted) for c in hog] == [False, False, True, False]  # idle since 3.0; never the busy one
    assert not lone.aborted and not pair.aborted
    assert (guard.open_connections, guard.evicted, guard.refused) == (6, 1, 0)


def test_the_last_slots_are_kept_for_callers_inside_the_network() -> None:
    guard = ConnectionGuard(Limits(max_connections=6, max_connections_per_address=6, reserved_for_internal=2))
    assert all(admit(guard, f"198.51.100.{index}", idle=None) for index in range(4))
    # Every connection is busy, so nobody can make room: the internet has used its share.
    assert admit(guard, "203.0.113.9", idle=None) is None
    # The health check comes from inside the VPC and still gets in, twice; then the total is reached.
    assert admit(guard, "10.0.1.5", idle=None) and admit(guard, "10.0.2.5", idle=None)
    assert admit(guard, "10.0.1.6", idle=None) is None
    assert (guard.open_connections, guard.refused) == (6, 2)


def test_the_slots_test_depends_on_the_real_address_rule_and_a_leftover_replacement_is_caught() -> None:
    """With "only 127.0.0.1 is inside" - what the siege tests set for themselves - the test above cannot pass:
    10.0.x.x is then an internet address. Nothing else in this file depends on the rule that way. The suite
    therefore checks after every test that the rule is the real one (conftest)."""
    import coa_entry.networks
    import coa_entry.server

    from .conftest import address_rule_left_replaced

    assert not address_rule_left_replaced()
    coa_entry.server.is_internal_address = lambda address: address == "127.0.0.1"
    try:
        guard = ConnectionGuard(Limits(max_connections=6, max_connections_per_address=6, reserved_for_internal=2))
        assert all(admit(guard, f"198.51.100.{index}", idle=None) for index in range(4))
        assert admit(guard, "10.0.1.5", idle=None) is None  # refused: 10.0.x.x counts as an internet address
    finally:
        assert address_rule_left_replaced()  # noticed, and put back
    assert coa_entry.server.is_internal_address is coa_entry.networks.is_internal_address
    assert not address_rule_left_replaced()


def test_a_stalled_unauthenticated_request_makes_room_only_after_the_idle_ones_and_after_its_grace() -> None:
    now = 100.0
    guard = ConnectionGuard(
        Limits(max_connections=4, max_connections_per_address=4, reserved_for_internal=0, stall_eviction_grace=2.0),
        clock=lambda: now,
    )
    working = admit(guard, "198.51.100.7", idle=None)  # the entry is working on it, or it is authenticated
    fresh_stall = admit(guard, "198.51.100.7", idle=None, stalled=99.0)  # stalled for 1 s: within the grace
    long_stall = admit(guard, "198.51.100.8", idle=None, stalled=90.0)
    longer_stall = admit(guard, "198.51.100.8", idle=None, stalled=80.0)
    assert working and fresh_stall and long_stall and longer_stall

    assert admit(guard, "203.0.113.9", idle=50.0) is not None  # the one stalled longest went
    assert [c.aborted for c in (working, fresh_stall, long_stall, longer_stall)] == [False, False, False, True]
    assert (guard.evicted, guard.evicted_stalled, guard.refused) == (0, 1, 0)

    assert admit(guard, "203.0.113.10", idle=None) is not None  # an idle connection goes before a stalled one
    assert not long_stall.aborted and (guard.evicted, guard.evicted_stalled) == (1, 1)

    assert admit(guard, "203.0.113.11", idle=None) is not None
    assert long_stall.aborted and (guard.evicted, guard.evicted_stalled) == (1, 2)

    # Left: a working connection, one stalled within its grace, two busy newcomers. Nobody can make room.
    assert admit(guard, "203.0.113.12", idle=None) is None
    assert not working.aborted and not fresh_stall.aborted and guard.refused == 1
    now = 102.5  # the grace has passed
    assert admit(guard, "203.0.113.12", idle=None) is not None
    assert fresh_stall.aborted and not working.aborted


def test_the_grace_does_not_protect_an_address_holding_more_than_half_its_allowance() -> None:
    """Otherwise a client could keep every slot by reopening its connections just before each grace ends."""
    guard = ConnectionGuard(
        Limits(max_connections=7, max_connections_per_address=4, reserved_for_internal=0, stall_eviction_grace=2.0),
        clock=lambda: 100.0,
    )
    heavy = [admit(guard, "198.51.100.7", idle=None, stalled=started) for started in (99.9, 99.5, 99.7)]
    modest = [admit(guard, "198.51.100.8", idle=None, stalled=started) for started in (99.0, 99.1)]
    lone = admit(guard, "203.0.113.9", idle=None, stalled=98.5)  # the longest wait of all, still within the grace
    working = admit(guard, "198.51.100.7", idle=None)
    assert all(heavy) and all(modest) and lone and working  # 4 + 2 + 1 = the total

    # Everybody is within the 2 s grace. Only the address holding 4 of its 4 has none: its longest wait goes.
    assert admit(guard, "203.0.113.20", idle=None) is not None
    assert [c.aborted for c in heavy] == [False, True, False]
    assert admit(guard, "203.0.113.21", idle=None) is not None  # it still holds 3 > 2
    assert [c.aborted for c in heavy] == [False, True, True]
    # Now it holds 2 = half: the grace protects what is left, as it protects everybody else.
    assert admit(guard, "203.0.113.22", idle=None) is None
    assert not any(c.aborted for c in (*modest, lone, working, heavy[0]))
    assert (guard.evicted_stalled, guard.refused) == (2, 1)


def test_a_client_that_has_just_connected_is_not_the_idle_connection_that_makes_room() -> None:
    """Between its handshake and its first request a new client looks idle. If it went first, the next
    connection that needs a slot - a hoarder reopening one, say - would close it before it had spoken. So
    anything parked or stalled goes before it."""
    now = [100.0]
    guard = ConnectionGuard(
        Limits(max_connections=4, max_connections_per_address=4, reserved_for_internal=0, stall_eviction_grace=2.0),
        clock=lambda: now[0],
    )
    newcomer = admit(guard, "203.0.113.9", idle=99.9)
    assert newcomer is not None
    newcomer.awaiting_first_request = True  # type: ignore[attr-defined]
    parked = admit(guard, "198.51.100.7", idle=99.95)  # has answered a request before; idle for less time
    stalled = admit(guard, "198.51.100.8", idle=None, stalled=90.0)
    busy = admit(guard, "198.51.100.9", idle=None)
    assert parked and stalled and busy

    assert admit(guard, "192.0.2.1", idle=None) is not None  # room is made by the parked one...
    assert (parked.aborted, stalled.aborted, newcomer.aborted) == (True, False, False)
    assert admit(guard, "192.0.2.2", idle=None) is not None  # ...then by the stalled one, not the newcomer
    assert (stalled.aborted, newcomer.aborted) == (True, False)
    assert (guard.evicted, guard.evicted_stalled, guard.evicted_new, guard.refused) == (1, 1, 0, 0)


def test_sparing_a_connection_that_has_not_spoken_yet_is_a_preference_not_an_exemption() -> None:
    """If connections that have said nothing yet could not be closed at all for some grace, enough of them -
    from addresses each within half its allowance, replaced before the grace runs out - would hold every slot
    without sending a byte, and a newcomer would be refused. When nothing parked or stalled is left the silent
    connections go: of the address holding most, the oldest first. How long one has been silent does not make
    it go sooner than the hoard's (a slow client, or an entry too busy to have read its request)."""
    now = [100.0]
    guard = ConnectionGuard(
        Limits(max_connections=5, max_connections_per_address=4, reserved_for_internal=0, stall_eviction_grace=2.0),
        clock=lambda: now[0],
    )
    hoard = [admit(guard, "198.51.100.7", idle=99.6), admit(guard, "198.51.100.7", idle=99.2)]  # 2 of 4: not heavy
    other = admit(guard, "198.51.100.8", idle=90.0)  # silent for 10 s, but its address holds fewer
    busy = [admit(guard, "198.51.100.9", idle=None), admit(guard, "198.51.100.9", idle=None)]
    assert all(hoard) and other and all(busy)
    for connection in (*hoard, other):
        connection.awaiting_first_request = True  # type: ignore[union-attr]

    bystander = admit(guard, "203.0.113.9", idle=99.99)
    assert bystander is not None  # admitted, where an exemption would have refused it
    bystander.awaiting_first_request = True  # type: ignore[attr-defined]
    assert [c.aborted for c in (*hoard, other)] == [False, True, False]  # most-holding address, its oldest
    assert (guard.evicted, guard.evicted_stalled, guard.evicted_new, guard.refused) == (0, 0, 1, 0)

    # The hoarder opens another. Every address with a silent new connection now holds one: the oldest goes,
    # which is not the bystander's.
    reopened = admit(guard, "198.51.100.7", idle=None)
    assert reopened is not None and (other.aborted, bystander.aborted, guard.evicted_new) == (True, False, 2)
    # Only when nothing of the three kinds is left is a newcomer refused.
    hoard[0].idle = bystander.idle = None  # their requests have arrived and are being worked on
    assert admit(guard, "192.0.2.50", idle=None) is None and guard.refused == 1


def test_a_heavy_holders_fresh_connections_get_no_such_grace() -> None:
    guard = ConnectionGuard(
        Limits(max_connections=3, max_connections_per_address=3, reserved_for_internal=0, stall_eviction_grace=2.0),
        clock=lambda: 100.0,
    )
    fresh = [admit(guard, "198.51.100.7", idle=99.9) for _ in range(3)]
    for connection in fresh:
        connection.awaiting_first_request = True  # type: ignore[union-attr]
    assert admit(guard, "203.0.113.9", idle=None) is not None  # 3 of 3 is more than half: no grace
    assert sum(connection.aborted for connection in fresh) == 1  # type: ignore[union-attr]


def test_an_address_at_its_cap_gives_up_its_own_stalled_request_not_somebody_elses() -> None:
    guard = ConnectionGuard(
        Limits(max_connections=20, max_connections_per_address=2, reserved_for_internal=0, stall_eviction_grace=2.0),
        clock=lambda: 100.0,
    )
    mine = admit(guard, "198.51.100.7", idle=None, stalled=95.0)
    busy = admit(guard, "198.51.100.7", idle=None)
    other = admit(guard, "203.0.113.9", idle=None, stalled=10.0)  # stalled far longer, another address
    assert mine and busy and other
    assert admit(guard, "198.51.100.7", idle=None) is not None
    assert mine.aborted and not busy.aborted and not other.aborted
    assert admit(guard, "198.51.100.7", idle=None) is None  # both of its connections are working now


BIG = b"\0" * (32 * 1024 * 1024)  # far more than the socket buffers of a loopback connection hold


def cap_env(addresses: int, per_address: int) -> dict[str, str]:
    """Caps that ``addresses`` clients with ``per_address`` connections each fill exactly."""
    return {
        "ENTRY_MAX_CONNECTIONS": str(addresses * per_address),
        "ENTRY_MAX_CONNECTIONS_PER_ADDRESS": str(per_address),
        # Loopback counts as inside the VPC; without a reserve the bystander competes for the same slots.
        "ENTRY_RESERVED_INTERNAL_CONNECTIONS": "0",
    }


async def hoard(world: World, addresses: int, per_address: int, request: bytes) -> list:
    """Open ``addresses`` x ``per_address`` connections, send ``request`` on each, and read nothing."""
    hoarded = []
    for index in range(addresses):
        for _ in range(per_address):
            reader, writer = await connect_from(f"127.0.1.{index + 1}", world.port)
            writer.write(request)
            hoarded.append((reader, writer))
    await asyncio.gather(*(writer.drain() for _, writer in hoarded))
    return hoarded


async def unread_file_scenario(make_world: WorldFactory, addresses: int, per_address: int, observe: float):
    """Every slot is taken by a connection that asked for a large static
    file (no token needed) and reads nothing. Returns what a bystander got, at intervals over ``observe`` s."""
    world = await make_world(
        env=cap_env(addresses, per_address),
        guarded=True,
        site={"index.html": b"<html>app</html>", "downloads/big.bin": BIG},
    )
    guard = world.listener.guard
    hoarded = await hoard(world, addresses, per_address, b"GET /downloads/big.bin HTTP/1.1\r\nHost: x\r\n\r\n")
    await asyncio.sleep(3.0)  # longer than the eviction grace: every response is blocked on its client
    filled = guard.open_connections
    answers = []
    for _ in range(8):
        answers.append(await fresh_healthz("127.0.2.1", world.port))
        await asyncio.sleep(observe / 8)
    for _, writer in hoarded:
        writer.close()
    return filled, answers, guard


async def dripped_body_scenario(make_world: WorldFactory, addresses: int, per_address: int, observe: float):
    """Second scenario: every slot holds a chunked POST to /idp/ (public) that sends one byte now and
    then - within the idle limit, so the deadlines alone keep each of them for a long time."""
    world = await make_world(
        # Eviction alone: the minimum-rate rule is switched off, the idle and total deadlines are the defaults.
        env={**cap_env(addresses, per_address), "ENTRY_BODY_MIN_BYTES_PER_SECOND": "0"},
        guarded=True,
    )
    guard = world.listener.guard
    hoarded = await hoard(
        world,
        addresses,
        per_address,
        b"POST /idp/realms/platform/protocol/openid-connect/token HTTP/1.1\r\nHost: x\r\n"
        b"Content-Type: application/x-www-form-urlencoded\r\nTransfer-Encoding: chunked\r\n\r\n1\r\na\r\n",
    )

    async def drip() -> None:
        while True:
            await asyncio.sleep(5.0)
            for _, writer in hoarded:
                if not writer.is_closing():
                    writer.write(b"1\r\na\r\n")

    dripper = asyncio.create_task(drip())
    try:
        await asyncio.sleep(3.0)
        filled = guard.open_connections
        answers = []
        for _ in range(8):
            answers.append(await fresh_healthz("127.0.2.1", world.port))
            await asyncio.sleep(observe / 8)
    finally:
        dripper.cancel()
        await asyncio.gather(dripper, return_exceptions=True)
    for _, writer in hoarded:
        writer.close()
    return filled, answers, guard


async def test_clients_that_request_a_large_file_and_never_read_do_not_lock_out_a_bystander(
    make_world: WorldFactory,
) -> None:
    filled, answers, guard = await unread_file_scenario(make_world, addresses=10, per_address=2, observe=2.0)
    assert filled == 20
    assert answers == [b"HTTP/1.1 200 OK"] * 8
    assert guard.refused == 0 and guard.evicted_stalled >= 1 and guard.open_connections <= 20


async def test_clients_that_drip_a_request_body_do_not_lock_out_a_bystander(make_world: WorldFactory) -> None:
    filled, answers, guard = await dripped_body_scenario(make_world, addresses=10, per_address=2, observe=6.0)
    assert filled == 20
    assert answers == [b"HTTP/1.1 200 OK"] * 8
    assert guard.refused == 0 and guard.evicted_stalled >= 1


async def test_a_response_nobody_reads_is_abandoned_after_the_send_deadline(make_world: WorldFactory) -> None:
    world = await make_world(
        env={"ENTRY_SEND_STALL_TIMEOUT_SECONDS": "1"},
        guarded=True,
        site={"index.html": b"<html>app</html>", "downloads/big.bin": BIG},
    )
    guard = world.listener.guard
    guard.limits = Limits(send_stall_timeout=1, sweep_interval=0.1)
    reader, writer = await asyncio.open_connection("127.0.0.1", world.port)
    writer.write(b"GET /downloads/big.bin HTTP/1.1\r\nHost: x\r\n\r\n")
    await writer.drain()
    await asyncio.sleep(0.6)
    assert guard.open_connections == 1 and guard.timed_out == 0  # not before the deadline
    for _ in range(40):
        await asyncio.sleep(0.1)
        if guard.open_connections == 0:
            break
    assert (guard.open_connections, guard.timed_out) == (0, 1)
    writer.close()


async def test_a_slow_reader_that_keeps_taking_the_response_is_not_cut(make_world: WorldFactory) -> None:
    world = await make_world(guarded=True, site={"index.html": b"<html>app</html>", "downloads/big.bin": BIG})
    guard = world.listener.guard
    guard.limits = Limits(send_stall_timeout=1, sweep_interval=0.1)
    reader, writer = await asyncio.open_connection("127.0.0.1", world.port, limit=64 * 1024)
    writer.write(b"GET /downloads/big.bin HTTP/1.1\r\nHost: x\r\n\r\n")
    await writer.drain()
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=3)
    assert head.startswith(b"HTTP/1.1 200 ")
    received = 0
    started = time.monotonic()
    while received < len(BIG):  # 1 MiB at a time with a pause: several times the deadline in total
        chunk = await asyncio.wait_for(reader.read(1024 * 1024), timeout=5)
        assert chunk, "the entry closed a connection whose client was reading"
        received += len(chunk)
        if time.monotonic() - started < 3:
            await asyncio.sleep(0.1)
    assert received == len(BIG) and time.monotonic() - started > 2.5 and guard.timed_out == 0
    writer.close()


async def test_an_authenticated_stream_is_neither_cut_nor_evicted_while_its_client_does_not_read(
    make_world: WorldFactory, signing_key: SigningKey
) -> None:
    world = await make_world(
        env={
            "ENTRY_MAX_CONNECTIONS": "10",
            "ENTRY_MAX_CONNECTIONS_PER_ADDRESS": "1",
            "ENTRY_RESERVED_INTERNAL_CONNECTIONS": "0",
            # The question comes from the console's host, which here is this loopback address.
            "ENTRY_OIDC_CONSOLE_ADDRESSES": "127.0.1.1",
        },
        guarded=True,
    )
    guard = world.listener.guard
    guard.limits = Limits(
        max_connections=1,
        max_connections_per_address=1,
        reserved_for_internal=0,
        send_stall_timeout=1,
        stall_eviction_grace=0.3,
        sweep_interval=0.1,
    )
    body = b'{"mode": "flood"}'
    reader, writer = await connect_from("127.0.1.1", world.port)
    writer.write(
        b"POST /agentcore/serve/ HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
        + f"Authorization: Bearer {make_token(signing_key)}\r\nContent-Length: {len(body)}\r\n\r\n".encode()
        + body
    )
    await writer.drain()
    await asyncio.sleep(2.5)  # unread for longer than the send deadline and the eviction grace
    assert (guard.open_connections, guard.timed_out) == (1, 0)

    # The only slot is taken by a verified user's stream: a newcomer is refused rather than the stream cut.
    assert (await fresh_healthz("127.0.2.1", world.port)).startswith(b"HTTP/1.1 503 ")
    assert (guard.evicted, guard.evicted_stalled, guard.refused) == (0, 0, 1)

    answer = b""
    while b'data: {"type": "done"}' not in answer[-200:]:
        chunk = await asyncio.wait_for(reader.read(1024 * 1024), timeout=10)
        assert chunk, "the stream was cut"
        answer += chunk
    assert answer.startswith(b"HTTP/1.1 200 ")
    writer.close()


def _only_connection(world: World):
    (handler,) = world.listener.guard._handlers  # noqa: SLF001
    return handler


async def test_the_authenticated_mark_ends_with_its_request(make_world: WorldFactory, signing_key: SigningKey) -> None:
    """One verified request must not exempt the connection for good: the next request on it, unauthenticated,
    is subject to the send deadline again."""
    world = await make_world(guarded=True, site={"index.html": b"<html>app</html>", "downloads/big.bin": BIG})
    guard = world.listener.guard
    guard.limits = Limits(send_stall_timeout=1, sweep_interval=0.1)
    reader, writer = await asyncio.open_connection("127.0.0.1", world.port, limit=64 * 1024)
    body = b'{"mode": "gated"}'
    writer.write(
        b"POST /agentcore/serve/ HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
        + f"Authorization: Bearer {make_token(signing_key)}\r\nContent-Length: {len(body)}\r\n\r\n".encode()
        + body
    )
    await asyncio.wait_for(reader.readuntil(b"\n\n"), timeout=5)  # response head and the first event
    assert _only_connection(world).authenticated is True  # while the verified request runs
    world.agentcore.gate.set()
    await asyncio.wait_for(reader.readuntil(b"0\r\n\r\n"), timeout=5)  # the end of the chunked answer
    await asyncio.sleep(0.2)
    assert _only_connection(world).authenticated is False  # ...and not a moment longer

    # The same connection now asks for a large file without a token and does not read it.
    writer.write(b"GET /downloads/big.bin HTTP/1.1\r\nHost: x\r\n\r\n")
    await writer.drain()
    for _ in range(40):
        await asyncio.sleep(0.1)
        if guard.open_connections == 0:
            break
    assert (guard.open_connections, guard.timed_out) == (0, 1)
    writer.close()


async def test_a_connection_is_marked_authenticated_only_after_its_token_has_verified(
    make_world: WorldFactory, signing_key: SigningKey, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While the token is still being checked - and whenever the check fails - the connection is an
    unauthenticated one: evictable, and subject to the send deadline."""
    from coa_entry.tokens import TokenVerifier

    world = await make_world(guarded=True)
    checking, release = asyncio.Event(), asyncio.Event()
    verify = TokenVerifier.verify

    async def slow_verify(self: TokenVerifier, token: str, **kwargs: object):
        checking.set()
        await release.wait()
        return await verify(self, token, **kwargs)

    monkeypatch.setattr(TokenVerifier, "verify", slow_verify)

    async def post(token: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        reader, writer = await asyncio.open_connection("127.0.0.1", world.port)
        body = b'{"mode": "gated"}'
        writer.write(
            b"POST /agentcore/serve/ HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
            + f"Authorization: Bearer {token}\r\nContent-Length: {len(body)}\r\n\r\n".encode()
            + body
        )
        await writer.drain()
        return reader, writer

    # A token that will not verify: never marked, neither during the check nor after the 401.
    reader, writer = await post(make_token(signing_key, aud="another-client"))
    await asyncio.wait_for(checking.wait(), timeout=5)
    assert _only_connection(world).authenticated is False
    release.set()
    assert (await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)).startswith(b"HTTP/1.1 401 ")
    assert _only_connection(world).authenticated is False
    writer.close()
    await asyncio.sleep(0.2)

    # A valid token: not marked while it is being checked, marked once it has verified.
    checking.clear()
    release.clear()
    reader, writer = await post(make_token(signing_key))
    await asyncio.wait_for(checking.wait(), timeout=5)
    assert _only_connection(world).authenticated is False
    release.set()
    await asyncio.wait_for(reader.readuntil(b"\n\n"), timeout=5)
    assert _only_connection(world).authenticated is True
    world.agentcore.gate.set()
    writer.close()


async def test_a_request_body_below_the_minimum_rate_gets_408_before_the_other_deadlines(
    make_world: WorldFactory,
) -> None:
    world = await make_world(
        env={
            "ENTRY_BODY_MIN_BYTES_PER_SECOND": "100",
            "ENTRY_BODY_RATE_GRACE_SECONDS": "1",
            "ENTRY_BODY_IDLE_TIMEOUT_SECONDS": "10",
            "ENTRY_BODY_TIMEOUT_SECONDS": "60",
        },
        guarded=True,
    )
    reader, writer = await asyncio.open_connection("127.0.0.1", world.port)
    writer.write(
        b"POST /idp/realms/platform/protocol/openid-connect/token HTTP/1.1\r\nHost: x\r\n"
        b"Content-Type: application/x-www-form-urlencoded\r\nTransfer-Encoding: chunked\r\n\r\n1\r\na\r\n"
    )
    started = time.monotonic()

    async def drip() -> None:
        while True:
            await asyncio.sleep(0.4)  # 2.5 bytes a second: never idle, far below the minimum
            writer.write(b"1\r\na\r\n")

    dripper = asyncio.create_task(drip())
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=8)
    finally:
        dripper.cancel()
    assert b" 408 " in head.split(b"\r\n", 1)[0] and b"Connection: close" in head
    assert 1.0 < time.monotonic() - started < 5
    assert world.idp.requests == []  # nothing was forwarded
    writer.close()


async def test_a_request_body_that_arrives_at_a_fair_rate_is_forwarded(make_world: WorldFactory) -> None:
    world = await make_world(
        env={"ENTRY_BODY_MIN_BYTES_PER_SECOND": "100", "ENTRY_BODY_RATE_GRACE_SECONDS": "1"}, guarded=True
    )
    reader, writer = await asyncio.open_connection("127.0.0.1", world.port)
    writer.write(
        b"POST /idp/realms/platform/protocol/openid-connect/token HTTP/1.1\r\nHost: x\r\n"
        b"Content-Type: application/x-www-form-urlencoded\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
    )
    for _ in range(6):  # 400 bytes every 0.5 s for 3 s: 800 bytes a second
        writer.write(b"190\r\n" + b"a" * 400 + b"\r\n")
        await writer.drain()
        await asyncio.sleep(0.5)
    writer.write(b"0\r\n\r\n")
    data = await asyncio.wait_for(reader.read(), timeout=5)
    assert data.startswith(b"HTTP/1.1 200 ") or data.startswith(b"HTTP/1.1 4")  # the provider's answer, not a 408
    assert b" 408 " not in data.split(b"\r\n", 1)[0]
    assert len(world.idp.requests) == 1
    writer.close()


async def test_tls_handshake_that_never_happens_is_cut() -> None:
    from aiohttp import web

    _, leaf, key = make_ca_and_leaf()
    from coa_entry.tls import context_from_pem

    runner = web.AppRunner(web.Application())
    await runner.setup()
    sock = listening_socket("127.0.0.1", 0)
    listener = await start_listener(
        runner, sock, ssl_context=context_from_pem(leaf, key), limits=Limits(tls_handshake_timeout=1)
    )
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", sock.getsockname()[1])
        started = time.monotonic()
        closed, _ = await closed_within(reader, 5)
        assert closed and 0.9 < time.monotonic() - started < 3
        writer.close()
    finally:
        await listener.close()
        await runner.cleanup()


async def test_over_tls_too_an_unread_file_is_abandoned_and_makes_room(tmp_path) -> None:
    """Production serves over TLS: the same flow-control signal must arrive through the TLS layer."""
    from aiohttp import web
    from coa_entry.tls import context_from_pem

    ca, leaf, key = make_ca_and_leaf()
    big = tmp_path / "big.bin"
    big.write_bytes(BIG)

    async def serve(_request: web.Request) -> web.StreamResponse:
        return web.FileResponse(big)

    app = web.Application()
    app.router.add_get("/big.bin", serve)
    runner = web.AppRunner(app)
    await runner.setup()
    sock = listening_socket("127.0.0.1", 0)
    limits = Limits(
        max_connections=1,
        max_connections_per_address=1,
        reserved_for_internal=0,
        send_stall_timeout=2,
        stall_eviction_grace=0.5,
        sweep_interval=0.1,
    )
    listener = await start_listener(runner, sock, ssl_context=context_from_pem(leaf, key), limits=limits)
    port = sock.getsockname()[1]
    trust = ssl.create_default_context(cadata=ca)
    trust.check_hostname = False
    try:
        # 1. Abandoned by the send deadline.
        _, writer = await asyncio.open_connection("127.0.0.1", port, ssl=trust, limit=64 * 1024)
        writer.write(b"GET /big.bin HTTP/1.1\r\nHost: x\r\n\r\n")
        await writer.drain()
        await asyncio.sleep(1.0)
        assert (listener.guard.open_connections, listener.guard.timed_out) == (1, 0)
        for _ in range(40):
            await asyncio.sleep(0.1)
            if listener.guard.open_connections == 0:
                break
        assert (listener.guard.open_connections, listener.guard.timed_out) == (0, 1)
        writer.close()

        # 2. Evicted for a newcomer before the deadline.
        _, writer = await asyncio.open_connection("127.0.0.1", port, ssl=trust, limit=64 * 1024)
        writer.write(b"GET /big.bin HTTP/1.1\r\nHost: x\r\n\r\n")
        await writer.drain()
        await asyncio.sleep(1.0)
        _, newcomer = await asyncio.open_connection("127.0.0.1", port, ssl=trust, local_addr=("127.0.2.1", 0))
        await asyncio.sleep(0.2)
        assert (listener.guard.evicted_stalled, listener.guard.refused, listener.guard.open_connections) == (1, 0, 1)
        newcomer.close()
        writer.close()
    finally:
        await listener.close()
        await runner.cleanup()


async def _handshake(port: int, context: ssl.SSLContext) -> str:
    reader, writer = await asyncio.open_connection("127.0.0.1", port, ssl=context)
    try:
        return writer.get_extra_info("cipher")[0]
    finally:
        writer.close()


async def test_tls_floor_and_cipher_suites() -> None:
    """TLS 1.2 or newer, and under TLS 1.2 only forward-secret AEAD suites (no CBC)."""
    from aiohttp import web
    from coa_entry import tls

    ca, leaf, key = make_ca_and_leaf()
    server_context = tls.context_from_pem(leaf, key)
    assert server_context.minimum_version == ssl.TLSVersion.TLSv1_2 == tls.MINIMUM_TLS_VERSION
    names = {suite["name"] for suite in server_context.get_ciphers() if suite["protocol"] == "TLSv1.2"}
    assert names and all("GCM" in name or "CHACHA20" in name for name in names)

    runner = web.AppRunner(web.Application())
    await runner.setup()
    sock = listening_socket("127.0.0.1", 0)
    listener = await start_listener(runner, sock, ssl_context=server_context, limits=Limits())
    port = sock.getsockname()[1]

    def client(**settings: object) -> ssl.SSLContext:
        context = ssl.create_default_context(cadata=ca)
        for name, value in settings.items():
            setattr(context, name, value)
        return context

    try:
        only_tls12 = client(maximum_version=ssl.TLSVersion.TLSv1_2)
        assert "GCM" in await _handshake(port, only_tls12)
        gcm = client(maximum_version=ssl.TLSVersion.TLSv1_2)
        gcm.set_ciphers("ECDHE-ECDSA-AES256-GCM-SHA384")
        assert await _handshake(port, gcm) == "ECDHE-ECDSA-AES256-GCM-SHA384"
        for cbc_suite in ("ECDHE-ECDSA-AES256-SHA384", "ECDHE-ECDSA-AES128-SHA256"):
            cbc = client(maximum_version=ssl.TLSVersion.TLSv1_2)
            cbc.set_ciphers(cbc_suite)
            with pytest.raises((ssl.SSLError, ConnectionError)):
                await _handshake(port, cbc)
        assert (await _handshake(port, client())).startswith("TLS_")  # TLS 1.3 by default
    finally:
        await listener.close()
        await runner.cleanup()


def test_the_floor_is_set_by_the_entry_not_left_to_the_library_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """The contexts take their floor from the entry's constant (today's library default happens to equal it)."""
    from coa_entry import tls

    assert ssl.TLSVersion.TLSv1_2 == tls.MINIMUM_TLS_VERSION
    monkeypatch.setattr(tls, "MINIMUM_TLS_VERSION", ssl.TLSVersion.TLSv1_3)
    assert tls._context().minimum_version == ssl.TLSVersion.TLSv1_3


# ── entry-iam mode: /api/ and /files/ under the connection rules (docs/cn/interfaces/api-auth.md) ─────────────


async def test_an_authorized_api_request_waiting_on_the_upstream_is_not_evicted_at_the_cap(
    moto_aws: None, make_world: WorldFactory
) -> None:
    """The API may take up to 29 s. An authorized request that is waiting for it must not make room."""
    world = await make_world(
        iam=True,
        guarded=True,
        env={
            "ENTRY_MAX_CONNECTIONS": "10",
            "ENTRY_MAX_CONNECTIONS_PER_ADDRESS": "1",
            "ENTRY_RESERVED_INTERNAL_CONNECTIONS": "0",
        },
    )
    guard = world.listener.guard
    guard.limits = Limits(
        max_connections=1,
        max_connections_per_address=1,
        reserved_for_internal=0,
        stall_eviction_grace=0.2,
        sweep_interval=0.1,
    )
    world.iam_api.delay_seconds = 3.0
    reader, writer = await connect_from("127.0.1.1", world.port)
    writer.write(
        b"GET /api/namespaces/0b6f5c0e-1111-4222-8333-444455556666/metrics HTTP/1.1\r\nHost: x\r\n"
        b"Authorization: Bearer alice\r\nConnection: close\r\n\r\n"
    )
    await asyncio.wait_for(world.iam_api.in_flight.wait(), timeout=5)
    await asyncio.sleep(1.0)  # far longer than the eviction grace
    assert _only_connection(world).authenticated is True
    assert _only_connection(world).unbounded_send is False  # an API answer keeps its send deadline
    assert (await fresh_healthz("127.0.2.1", world.port)).startswith(b"HTTP/1.1 503 ")
    assert (guard.evicted, guard.evicted_stalled, guard.refused) == (0, 0, 1)
    answer = await asyncio.wait_for(reader.read(), timeout=10)
    assert answer.startswith(b"HTTP/1.1 200 ")
    writer.close()


async def test_an_api_request_is_an_unauthenticated_one_until_the_authorizer_has_allowed_it(
    moto_aws: None, make_world: WorldFactory
) -> None:
    world = await make_world(iam=True, guarded=True)
    seen: list[bool] = []
    decide = world.authorizer.decide

    def watching(event):
        seen.append(_only_connection(world).authenticated)
        return decide(event)

    world.authorizer.decide = watching
    for token, status in (("Bearer mallory", b"403"), ("Bearer alice", b"200")):
        reader, writer = await asyncio.open_connection("127.0.0.1", world.port)
        writer.write(
            b"GET /api/namespaces/0b6f5c0e-1111-4222-8333-444455556666/metrics HTTP/1.1\r\nHost: x\r\n"
            + f"Authorization: {token}\r\n\r\n".encode()
        )
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
        assert head.split(b" ")[1] == status
        if status == b"403":
            assert _only_connection(world).authenticated is False  # a denied request was never marked
        writer.close()
        await asyncio.sleep(0.1)
    assert seen == [False, False]  # not while the authorizer is being asked, either


async def _ticket_for(world: World, body: bytes) -> str:
    from coa_common import download_tickets

    from .conftest import DOWNLOAD_BUCKETS

    namespace = "0b6f5c0e-1111-4222-8333-444455556666"
    key = f"proposals/{namespace}/p-1/latest/matches.json"
    world.s3.put_object(Bucket=DOWNLOAD_BUCKETS["ontology"], Key=key, Body=body, ContentType="application/json")
    return download_tickets.mint_download_ticket(
        world.s3,
        bucket=DOWNLOAD_BUCKETS["ontology"],
        store="ontology",
        key=key,
        authz=download_tickets.proposal_authz(namespace, "p-1"),
        expires_in=600,
    )


async def test_a_large_download_to_a_slow_but_live_reader_is_not_cut_by_the_send_deadline(
    moto_aws: None, make_world: WorldFactory
) -> None:
    world = await make_world(iam=True, guarded=True)
    guard = world.listener.guard
    guard.limits = Limits(send_stall_timeout=1, sweep_interval=0.1)
    reference = await _ticket_for(world, BIG)
    reader, writer = await asyncio.open_connection("127.0.0.1", world.port, limit=64 * 1024)
    writer.write(f"GET {reference} HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer alice\r\n\r\n".encode())
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
    assert head.startswith(b"HTTP/1.1 200 ") and f"Content-Length: {len(BIG)}".encode() in head
    received, started = 0, time.monotonic()
    while received < len(BIG):  # 1 MiB at a time with pauses: three times the send deadline in total
        chunk = await asyncio.wait_for(reader.read(1024 * 1024), timeout=5)
        assert chunk, "the entry cut a download whose reader was alive"
        received += len(chunk)
        if time.monotonic() - started < 3:
            await asyncio.sleep(0.1)
    assert received == len(BIG) and time.monotonic() - started > 2.5 and guard.timed_out == 0
    writer.close()


async def test_a_download_nobody_reads_is_abandoned_but_never_evicted_for_a_newcomer(
    moto_aws: None, make_world: WorldFactory
) -> None:
    world = await make_world(
        iam=True,
        guarded=True,
        env={
            "ENTRY_MAX_CONNECTIONS": "10",
            "ENTRY_MAX_CONNECTIONS_PER_ADDRESS": "1",
            "ENTRY_RESERVED_INTERNAL_CONNECTIONS": "0",
        },
    )
    guard = world.listener.guard
    guard.limits = Limits(
        max_connections=1,
        max_connections_per_address=1,
        reserved_for_internal=0,
        send_stall_timeout=2,
        stall_eviction_grace=0.2,
        sweep_interval=0.1,
    )
    reference = await _ticket_for(world, BIG)
    _, writer = await connect_from("127.0.1.1", world.port)
    writer.write(f"GET {reference} HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer alice\r\n\r\n".encode())
    await writer.drain()
    await asyncio.sleep(1.0)
    # Unread for longer than the eviction grace: an authorized download does not make room...
    assert (await fresh_healthz("127.0.2.1", world.port)).startswith(b"HTTP/1.1 503 ")
    assert (guard.evicted_stalled, guard.refused, guard.open_connections) == (0, 1, 1)
    # ...but a reader that takes nothing at all for the send deadline is given up.
    for _ in range(40):
        await asyncio.sleep(0.1)
        if guard.open_connections == 0:
            break
    assert (guard.open_connections, guard.timed_out) == (0, 1)
    writer.close()
