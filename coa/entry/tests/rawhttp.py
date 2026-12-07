"""A raw HTTP/1.1 exchange, for request targets and headers that client libraries would normalise away."""

from __future__ import annotations

import asyncio
import ssl


async def raw_request(
    port: int,
    request: bytes,
    *,
    ssl_context: ssl.SSLContext | None = None,
    host: str = "127.0.0.1",
    source: str | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """Send ``request`` and read the answer to its end; ``source``: the loopback address to connect from."""
    local = (source, 0) if source else None
    reader, writer = await asyncio.open_connection(host, port, ssl=ssl_context, local_addr=local)
    try:
        writer.write(request)
        await writer.drain()
        data = await asyncio.wait_for(reader.read(), timeout=10)
    finally:
        writer.close()
    head, _, body = data.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split(" ")[1]) if lines and lines[0] else 0
    headers = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    return status, headers, body


def get(target: str, *extra_headers: str) -> bytes:
    lines = [f"GET {target} HTTP/1.1", "Host: 203.0.113.10:8443", "Connection: close", *extra_headers, "", ""]
    return "\r\n".join(lines).encode("latin-1")
