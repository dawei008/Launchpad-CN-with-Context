"""Structured logs. One JSON object per line; request logs carry the path but never a query string or a header.

Query strings are left out on purpose: the sign-in callback carries the authorization code in it and identity
provider URLs carry session state. Header values (``Authorization``, cookies, the forwarded token) are never logged.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from aiohttp import web

from .headers import REQUEST_ID_HEADER, SERVER_HEADER_VALUE
from .proxying import STATE_KEY, json_error, note
from .routing import FILES_PREFIX, HEALTH_PATH, first_segment

# Logged, never sent: the status of a request whose client went away before the answer.
CLIENT_CLOSED_STATUS = 499

access_logger = logging.getLogger("coa_entry.access")
logger = logging.getLogger(__name__)

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]


class JsonFormatter(logging.Formatter):
    """Formats a record as one JSON line; structured fields come from ``extra={"fields": {...}}``."""

    def format(self, record: logging.LogRecord) -> str:
        """Render the record."""
        entry: dict[str, object] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "event": record.getMessage(),
        }
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            entry.update(fields)
        if record.exc_info and record.exc_info[0] is not None:
            entry["exception"] = record.exc_info[0].__name__
        return json.dumps(entry, default=str)


def configure_logging(level: str = "INFO") -> None:
    """Send every log record to stdout as JSON."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    # aiohttp's own access log would print raw request lines, query string included.
    logging.getLogger("aiohttp.access").disabled = True


async def stamp_request_id(request: web.Request, response: web.StreamResponse) -> None:
    """``on_response_prepare`` hook: every response, streamed or not, carries the entry's request id."""
    request_id = request.get(STATE_KEY, {}).get("request_id")
    if request_id:
        response.headers[REQUEST_ID_HEADER] = str(request_id)
    # No software name or version, the entry's or an upstream's.
    response.headers["Server"] = SERVER_HEADER_VALUE


@web.middleware
async def request_middleware(request: web.Request, handler: Handler) -> web.StreamResponse:
    """Assign a request id, turn unexpected failures into a generic 500, and write the access log line."""
    request_id = uuid.uuid4().hex
    note(request, request_id=request_id)
    started = time.monotonic()
    status = 500
    try:
        try:
            response = await handler(request)
        except web.HTTPException as exc:
            response = exc
        except asyncio.CancelledError:
            # The handler was cancelled: the client closed the connection before its answer (the listener
            # cancels the handler of a connection that is lost), or the entry is stopping. No answer was sent,
            # so no status describes it; 499 is the conventional "client closed request", and it is not a
            # server error - a 500 here would count every page change in a browser as a failure of the entry.
            status = CLIENT_CLOSED_STATUS
            transport = request.transport
            note(request, client_closed=transport is None or transport.is_closing())
            raise
        except Exception:  # noqa: BLE001 - last line of defence; details go to the log only
            logger.exception("unhandled_error", extra={"fields": {"request_id": request_id}})
            response = json_error(500, "Internal error.", requestId=request_id)
        status = response.status
        return response
    finally:
        path = request.raw_path.partition("?")[0]
        if first_segment(path) == FILES_PREFIX.strip("/"):
            # What follows the prefix is a download ticket (or an attempt at one): it is not written down -
            # whatever the spelling of the prefix. "/FILES/<ticket>" is a 404, and its ticket still redeemable.
            path = FILES_PREFIX + "<ticket>"
        if path != HEALTH_PATH or status != 200:
            state = request.get(STATE_KEY, {})
            access_logger.info(
                "request",
                extra={
                    "fields": {
                        "request_id": request_id,
                        "client_ip": request.remote,
                        "method": request.method,
                        "path": path[:512],
                        "status": status,
                        "duration_ms": round((time.monotonic() - started) * 1000, 1),
                        **{key: value for key, value in state.items() if key != "request_id"},
                    }
                },
            )
