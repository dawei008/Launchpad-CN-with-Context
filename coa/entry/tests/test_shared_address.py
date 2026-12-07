"""A named shared address: the Launchpad console's host, which carries every console user.

COA's pages are served by the Launchpad console, and the console's host forwards their API
calls, questions and MCP calls to the entry. So every console user reaches the entry from
that one address, and each bound the entry keeps per source address would be shared by all
of them: 50 open connections, the request-body shares, 16 writes going on without their
client. ``ENTRY_SHARED_ADDRESSES`` names such an address; it may hold half of each total
instead. Every other address keeps the ordinary bounds.

The last tests put a real nginx, configured the way the console host's is for these paths,
in front of the real listener.
"""

from __future__ import annotations

import asyncio
import shutil
import socket
import subprocess
from pathlib import Path

import aiohttp
import pytest
from coa_entry.config import ConfigError, load_config
from coa_entry.networks import SHARED_ADDRESS_FRACTION, shared_address_share
from coa_entry.proxying import BodyBudget, BudgetExhaustedError, ShareExhaustedError
from coa_entry.server import ConnectionGuard, Limits

from .conftest import WorldFactory
from .fakes import SigningKey, make_token
from .rawhttp import get, raw_request
from .test_api_auth import APPROVE, _lines, _until, request_bytes
from .test_listener import admit

BASE = {"ENTRY_PUBLIC_ORIGIN": "https://203.0.113.10:8443", "AWS_REGION": "cn-northwest-1"}
HOST = "198.51.100.8"  # the console host, as the entry sees it
OFFICE = "203.0.113.9"  # any other address


# ── the rule ──────────────────────────────────────────────────────────────────


def test_a_shared_address_may_hold_half_of_a_total_and_never_less_than_an_ordinary_one() -> None:
    assert SHARED_ADDRESS_FRACTION == 2
    assert shared_address_share(2000, 50) == 1000
    assert shared_address_share(128, 16) == 64
    assert shared_address_share(60, 50) == 50  # a half that would be less than the ordinary share
    assert shared_address_share(1, 1) == 1


def test_with_the_default_caps_the_console_host_gets_1000_connections_and_everybody_else_50() -> None:
    env = {**BASE, "ENTRY_ALLOW_PLAINTEXT": "true", "ENTRY_SHARED_ADDRESSES": HOST}
    limits = load_config(env).limits
    assert limits.shared_addresses == frozenset({HOST})
    assert limits.per_address_cap(HOST) == 1000 == limits.max_connections // 2
    assert limits.per_address_cap(OFFICE) == 50
    # Half of the listener is always there for whoever calls the entry directly.
    assert limits.max_connections - limits.per_address_cap(HOST) >= 1000
    # Not named, nothing changes: the default configuration has no shared address.
    plain = load_config({**BASE, "ENTRY_ALLOW_PLAINTEXT": "true"})
    assert plain.shared_addresses == () and plain.limits.per_address_cap(HOST) == 50


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("", ()),
        ("198.51.100.8", ("198.51.100.8",)),
        (" 198.51.100.8 , 198.51.100.9 ", ("198.51.100.8", "198.51.100.9")),
        ("198.51.100.8 198.51.100.8", ("198.51.100.8",)),
        ("2001:db8::1", ("2001:db8::1",)),
    ],
)
def test_the_addresses_are_ip_literals_separated_by_commas_or_spaces(value: str, expected: tuple[str, ...]) -> None:
    config = load_config({**BASE, "ENTRY_ALLOW_PLAINTEXT": "true", "ENTRY_SHARED_ADDRESSES": value})
    assert config.shared_addresses == expected


@pytest.mark.parametrize(
    "value",
    [
        "console.example.com",
        "https://198.51.100.8:8443",
        "198.51.100.8:8443",
        "198.51.100.0/24",
        "0.0.0.0/0",
        "*",
        "198.51.100.008",  # would never equal the peer's address as the listener spells it
        "2001:0db8:0000:0000:0000:0000:0000:0001",
        "198.51.100.8;198.51.100.9",
    ],
)
def test_anything_that_is_not_one_address_stops_the_entry_at_start(value: str) -> None:
    """No range and no wildcard: a typo must not hand half of the listener to a network."""
    with pytest.raises(ConfigError, match="ENTRY_SHARED_ADDRESSES"):
        load_config({**BASE, "ENTRY_ALLOW_PLAINTEXT": "true", "ENTRY_SHARED_ADDRESSES": value})


# ── connections ───────────────────────────────────────────────────────────────


def test_the_shared_address_fills_half_of_the_listener_and_the_other_half_stays_for_the_rest() -> None:
    guard = ConnectionGuard(
        Limits(
            max_connections=20,
            max_connections_per_address=2,
            reserved_for_internal=0,
            shared_addresses=frozenset({HOST}),
        )
    )
    busy = [admit(guard, HOST, idle=None) for _ in range(10)]
    assert all(busy)
    # Every one of its connections is working: the eleventh is refused, as the third of an ordinary address is.
    assert admit(guard, HOST, idle=None) is None
    assert admit(guard, OFFICE, idle=None) and admit(guard, OFFICE, idle=None)
    assert admit(guard, OFFICE, idle=None) is None
    # The half the shared address cannot take: four more addresses with two connections each.
    for index in range(4):
        assert admit(guard, f"192.0.2.{index + 1}", idle=None) and admit(guard, f"192.0.2.{index + 1}", idle=None)
    assert guard.open_connections == 20 and guard.refused == 2
    assert not any(connection.aborted for connection in busy if connection)


def test_at_its_cap_the_shared_address_recycles_its_own_parked_connections_first() -> None:
    """What the console host's nginx keeps open between requests goes before anybody is refused."""
    guard = ConnectionGuard(
        Limits(
            max_connections=8,
            max_connections_per_address=1,
            reserved_for_internal=0,
            shared_addresses=frozenset({HOST}),
        )
    )
    parked = admit(guard, HOST, idle=3.0)
    working = [admit(guard, HOST, idle=None) for _ in range(3)]
    bystander = admit(guard, OFFICE, idle=1.0)
    assert parked and all(working) and bystander
    assert admit(guard, HOST, idle=None) is not None
    assert parked.aborted and not bystander.aborted and guard.evicted == 1 and guard.refused == 0
    assert admit(guard, HOST, idle=None) is None  # four working connections: its half of eight


def test_holding_a_few_of_its_many_slots_does_not_make_the_shared_address_a_heavy_holder() -> None:
    """A request still arriving loses its grace above half of the address's OWN allowance, not of the ordinary one."""
    limits = Limits(
        max_connections=40,
        max_connections_per_address=2,
        reserved_for_internal=0,
        stall_eviction_grace=2.0,
        shared_addresses=frozenset({HOST}),
    )
    now = [100.0]
    guard = ConnectionGuard(limits, clock=lambda: now[0])
    # Five connections of the host, each with a request that began arriving one second ago (inside the grace).
    arriving = [admit(guard, HOST, idle=None, stalled=99.0) for _ in range(5)]
    assert all(arriving)
    # The listener is full of other people's working connections.
    for index in range(35):
        assert admit(guard, f"192.0.2.{index + 1}", idle=None)
    assert admit(guard, "203.0.113.200", idle=None) is None
    assert not any(connection.aborted for connection in arriving if connection)
    # With the ordinary cap of 2 as the yardstick, five connections would have been "more than half" and evictable.
    ordinary = ConnectionGuard(
        Limits(max_connections=40, max_connections_per_address=10, reserved_for_internal=0, stall_eviction_grace=2.0),
        clock=lambda: now[0],
    )
    heavy = [admit(ordinary, HOST, idle=None, stalled=99.0) for _ in range(6)]
    for index in range(34):
        assert admit(ordinary, f"192.0.2.{index + 1}", idle=None)
    assert admit(ordinary, "203.0.113.200", idle=None) is not None
    assert sum(1 for connection in heavy if connection and connection.aborted) == 1


def test_a_refusal_is_logged_with_the_cap_that_was_met_and_not_once_per_connection(caplog) -> None:
    now = [0.0]
    limits = Limits(max_connections=20, max_connections_per_address=2, reserved_for_internal=0)
    guard = ConnectionGuard(limits, clock=lambda: now[0])
    assert admit(guard, HOST, idle=None) and admit(guard, HOST, idle=None)
    with caplog.at_level("WARNING"):
        for _ in range(50):
            assert admit(guard, HOST, idle=None) is None
        now[0] = 11.0
        assert admit(guard, HOST, idle=None) is None
    lines = [record.fields for record in caplog.records if record.getMessage() == "connection_refused"]
    assert len(lines) == 2 and guard.refused == 51
    # The console host at the ordinary cap: the entry was not told that this address is shared.
    assert lines[0] == {
        "client_ip": HOST,
        "scope": "address",
        "cap": 2,
        "shared_address": False,
        "refused_since_last_line": 1,
        "refused_since_start": 1,
    }
    assert (lines[1]["refused_since_last_line"], lines[1]["refused_since_start"]) == (50, 51)


# ── request bodies ────────────────────────────────────────────────────────────

MIB = 1024 * 1024


def budget(shared: frozenset[str] = frozenset({HOST})) -> BodyBudget:
    return BodyBudget(
        "api", 256 * MIB, user_share_bytes=40 * MIB, address_share_bytes=80 * MIB, shared_addresses=shared
    )


def test_the_users_behind_the_shared_address_may_have_half_of_the_body_budget_set_aside() -> None:
    bodies = budget()
    # Twelve users with a 10 MiB body each: 120 MiB from one address, more than an ordinary address's 80.
    holds = [bodies.take(10 * MIB, user=f"user-{index}", address=HOST) for index in range(12)]
    assert bodies.held_bytes == 120 * MIB
    with pytest.raises(ShareExhaustedError):
        bodies.take(10 * MIB, user="user-12", address=HOST)  # 130 would be over its half of 256
    # Somebody else is not affected by what the console's users hold.
    other = bodies.take(10 * MIB, user="direct", address=OFFICE)
    for hold in [*holds, other]:
        hold.release()
    assert bodies.held_bytes == 0


def test_one_user_behind_the_shared_address_is_still_bound_by_the_users_share() -> None:
    bodies = budget()
    for _ in range(4):
        bodies.take(10 * MIB, user="alice", address=HOST)
    with pytest.raises(ShareExhaustedError):
        bodies.take(10 * MIB, user="alice", address=HOST)
    bodies.take(10 * MIB, user="bob", address=HOST)


def test_an_ordinary_address_keeps_its_share_and_the_budget_its_limit() -> None:
    bodies = budget()
    for index in range(8):
        bodies.take(10 * MIB, user=f"user-{index}", address=OFFICE)
    with pytest.raises(ShareExhaustedError):
        bodies.take(10 * MIB, user="user-8", address=OFFICE)
    # The whole is still bounded: the shared address's half, an office's share, and two more offices fill it.
    for index in range(12):
        bodies.take(10 * MIB, user=f"console-{index}", address=HOST)
    for index in range(5):
        bodies.take(10 * MIB, user=f"third-{index}", address="192.0.2.4")
    assert bodies.held_bytes == 250 * MIB
    with pytest.raises(BudgetExhaustedError):
        bodies.take(10 * MIB, user="late", address="192.0.2.5")
    # Without the address being named, it is an address like any other.
    plain = budget(frozenset())
    for index in range(8):
        plain.take(10 * MIB, user=f"user-{index}", address=HOST)
    with pytest.raises(ShareExhaustedError):
        plain.take(10 * MIB, user="user-8", address=HOST)


# ── the real listener ─────────────────────────────────────────────────────────


async def test_on_the_listener_the_named_address_gets_its_half_and_another_address_its_ordinary_cap(
    make_world: WorldFactory,
) -> None:
    world = await make_world(
        guarded=True,
        env={
            "ENTRY_MAX_CONNECTIONS": "40",
            "ENTRY_MAX_CONNECTIONS_PER_ADDRESS": "4",
            "ENTRY_RESERVED_INTERNAL_CONNECTIONS": "0",
            "ENTRY_SHARED_ADDRESSES": "127.0.5.1",
            "ENTRY_API_TIMEOUT_SECONDS": "3",
        },
    )

    async def in_flight(source: str, count: int) -> list[int]:
        # The API never answers these: each holds its connection, working, until the entry gives up (504).
        answers = await asyncio.gather(
            *(raw_request(world.port, get("/api/slow"), source=source) for _ in range(count)), return_exceptions=True
        )
        return [answer[0] if isinstance(answer, tuple) else -1 for answer in answers]

    shared, ordinary = await asyncio.gather(in_flight("127.0.5.1", 22), in_flight("127.0.5.2", 6))
    # Twenty in flight at once from the named address: half of forty. Four from the other one.
    assert shared.count(504) == 20 and ordinary.count(504) == 4
    # The rest did not get a slot: refused at the door, or - a connection that had not sent its request yet -
    # closed to admit a later one of the same address. Either way the client sees its connection end.
    assert all(status in (503, 0, -1) for status in shared + ordinary if status != 504)
    guard = world.listener.guard
    assert guard.refused + guard.evicted_new == 4


async def test_writes_going_on_without_their_client_from_the_named_address_may_be_half_of_the_total(
    moto_aws: None, make_world, caplog
) -> None:
    world = await make_world(
        iam=True,
        guarded=True,
        env={
            "ENTRY_API_DETACHED_WRITES": "4",
            "ENTRY_API_DETACHED_WRITES_PER_ADDRESS": "1",
            "ENTRY_SHARED_ADDRESSES": "127.0.3.1",
        },
    )
    world.authorizer.delay_seconds = 0.8
    caplog.set_level("INFO", logger="coa_entry")  # the access line and the entry's own events are INFO

    async def leave_from(source: str) -> None:
        _, writer = await asyncio.open_connection("127.0.0.1", world.port, local_addr=(source, 0))
        writer.write(request_bytes("POST", APPROVE, "Authorization: Bearer alice"))
        await writer.drain()
        await asyncio.sleep(0.1)
        writer.transport.abort()
        await asyncio.sleep(0.05)

    for source in ("127.0.3.1", "127.0.3.1", "127.0.3.1", "127.0.3.2", "127.0.3.2"):
        await leave_from(source)
    await _until(lambda: len(_lines(caplog, "write_finished_without_client")) == 3)
    carried = [line.get("carried") for line in _lines(caplog, "request") if line["path"] == APPROVE]
    #          two of the named address (half of four), not its third; one of the other address, not its second
    assert carried == [True, True, False, True, False]


# ── behind a real nginx, as the console host forwards ─────────────────────────

NGINX = shutil.which("nginx")
needs_nginx = pytest.mark.skipif(NGINX is None, reason="nginx is not installed")

# What the console host's nginx does for these paths (launchpad/infra/ec2/nginx-site.sh): HTTP/1.1 to the
# entry with idle connections kept, no response buffering and a 900 s read timeout for answers that stream,
# buffering and 60 s for the API. Plain HTTP here; the host uses TLS, which changes nothing that is counted.
NGINX_CONF = """
daemon off;
pid {tmp}/nginx.pid;
error_log {tmp}/error.log warn;
worker_processes 1;
events {{ worker_connections 512; }}
http {{
  access_log off;
  client_body_temp_path {tmp}/body;
  proxy_temp_path {tmp}/proxy;
  fastcgi_temp_path {tmp}/fastcgi;
  uwsgi_temp_path {tmp}/uwsgi;
  scgi_temp_path {tmp}/scgi;
  upstream coa_entry {{
    server 127.0.0.1:{entry_port};
    keepalive 16;
  }}
  server {{
    listen 127.0.0.1:{port};
    location ^~ /coa/api/ {{
      rewrite ^/coa(/.*)$ $1 break;
      proxy_bind {source};
      proxy_http_version 1.1;
      proxy_set_header Connection "";
      proxy_set_header Host 203.0.113.10:8443;
      proxy_set_header Cookie "";
      client_max_body_size 10m;
      proxy_read_timeout 60s;
      proxy_pass http://coa_entry;
    }}
    location ^~ /coa/agentcore/ {{
      rewrite ^/coa(/.*)$ $1 break;
      proxy_bind {source};
      proxy_http_version 1.1;
      proxy_set_header Connection "";
      proxy_set_header Host 203.0.113.10:8443;
      proxy_set_header Cookie "";
      client_max_body_size 10m;
      proxy_buffering off;
      proxy_read_timeout 900s;
      proxy_pass http://coa_entry;
    }}
  }}
}}
"""


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


async def console_host(tmp_path: Path, entry_port: int, source: str) -> tuple[subprocess.Popen[bytes], int]:
    """Start nginx as the console host's, forwarding to the entry from ``source``; returns it and its port."""
    assert NGINX is not None
    port = free_port()
    conf = tmp_path / "nginx.conf"
    conf.write_text(NGINX_CONF.format(tmp=tmp_path, entry_port=entry_port, port=port, source=source))
    process = subprocess.Popen(  # noqa: ASYNC220, S603 - a fixed command, for the length of one test
        [NGINX, "-c", str(conf), "-p", str(tmp_path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    for _ in range(100):
        try:
            _reader, writer = await asyncio.open_connection("127.0.0.1", port)
        except OSError:
            await asyncio.sleep(0.05)
            continue
        writer.close()
        return process, port
    process.kill()
    raise AssertionError((tmp_path / "error.log").read_text() if (tmp_path / "error.log").exists() else "no nginx")


async def streams_through_the_console(
    make_world: WorldFactory, tmp_path: Path, signing_key: SigningKey, *, shared: bool, count: int
) -> tuple[list[int], list[bytes], list[bytes]]:
    """``count`` questions at once through nginx; returns statuses, first events and the rest of each answer."""
    source = "127.0.7.1"
    world = await make_world(
        guarded=True,
        env={
            "ENTRY_MAX_CONNECTIONS": "40",
            "ENTRY_MAX_CONNECTIONS_PER_ADDRESS": "4",
            "ENTRY_RESERVED_INTERNAL_CONNECTIONS": "0",
            **({"ENTRY_SHARED_ADDRESSES": source} if shared else {}),
            # Whose users' tokens it carries is told apart from how many connections it may hold: the entry
            # is told the first here in both cases, the second only when ``shared``.
            "ENTRY_OIDC_CONSOLE_ADDRESSES": source,
        },
    )
    nginx, port = await console_host(tmp_path, world.port, source)
    headers = {"Authorization": f"Bearer {make_token(signing_key)}"}
    try:
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=0)) as session:
            responses = await asyncio.gather(
                *(
                    session.post(
                        f"http://127.0.0.1:{port}/coa/agentcore/serve/", json={"mode": "gated"}, headers=headers
                    )
                    for _ in range(count)
                )
            )
            statuses = [response.status for response in responses]
            answering = [response for response in responses if response.status == 200]
            # The runtime holds the rest of every answer back: what arrives now came through nginx unbuffered.
            firsts = await asyncio.wait_for(
                asyncio.gather(*(response.content.readuntil(b"\n\n") for response in answering)), timeout=10
            )
            assert not world.agentcore.gate.is_set()
            # A quiet stretch in the middle of the answers: nothing closes them.
            await asyncio.sleep(2.0)
            assert world.listener.guard.open_connections >= len(answering)
            world.agentcore.gate.set()
            rests = await asyncio.wait_for(
                asyncio.gather(*(response.content.read() for response in answering)), timeout=10
            )
            for response in responses:
                response.release()
            return statuses, list(firsts), list(rests)
    finally:
        nginx.terminate()
        await asyncio.to_thread(nginx.wait, 10)


@needs_nginx
async def test_twelve_console_users_asking_at_once_all_get_their_streamed_answers(
    make_world: WorldFactory, tmp_path: Path, signing_key: SigningKey
) -> None:
    statuses, firsts, rests = await streams_through_the_console(
        make_world, tmp_path, signing_key, shared=True, count=12
    )
    assert statuses == [200] * 12
    assert all(b"forwardedToken" in first for first in firsts)
    assert rests == [b'data: {"type": "token", "text": "second"}\n\ndata: {"type": "done"}\n\n'] * 12


@needs_nginx
async def test_without_the_address_being_named_the_console_users_share_one_addresss_connections(
    make_world: WorldFactory, tmp_path: Path, signing_key: SigningKey
) -> None:
    """The console host as an ordinary address: its fifth question in flight is refused."""
    statuses, _firsts, rests = await streams_through_the_console(
        make_world, tmp_path, signing_key, shared=False, count=12
    )
    assert statuses.count(200) == 4 and len(rests) == 4
    # The entry answers a connection over the cap 503 and closes it. nginx has sent its request by then and
    # sees the connection end, so what the console's user gets is nginx's 502 (or the 503, if nginx read it).
    assert all(status in (502, 503) for status in statuses if status != 200)
