"""Stopping a turn that is being generated.

A console turn runs on its driver thread whatever the browser does (`services/chat_turns.py`),
so "stop generating" cannot be the browser closing its connection: the person asks the
server, and the server ends the turn. Two things have to happen, and they happen on two
threads:

* the request thread flips the turn's :class:`StopSwitch`;
* the DRIVER thread — the only one that iterates the producer — sees the switch at its next
  event, closes the producer (which closes the response of the agent's runtime and releases
  what the turn held) and writes the turn's end.

The driver is usually blocked reading the runtime's response when the switch flips. A
platform template sends a keep-alive every 15 s, another runtime may send nothing for
minutes, so the switch also ends that read: whoever opened the response registers it
(:func:`closes`) and :meth:`StopSwitch.request` shuts its connection down, which wakes the
reader at once. Nothing but the driver touches the producer, so there is no state for two
threads to disagree about.

This module imports nothing of the application: the data-plane wrapper
(`agentcore/runtime.py`) registers its response here without knowing what a turn is.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import socket
import threading
from collections.abc import Callable, Iterator
from typing import Any

logger = logging.getLogger(__name__)


class StopSwitch:
    """One turn's "stop generating": requested once, by whoever sent the turn."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._requested = False
        self._closers: list[Callable[[], None]] = []

    @property
    def requested(self) -> bool:
        return self._requested

    def request(self) -> bool:
        """Flip the switch and end every read registered on it. True for the request that
        flipped it, False for a repeat."""
        with self._lock:
            if self._requested:
                return False
            self._requested = True
            closers = list(self._closers)
        for closer in closers:
            _run(closer)
        return True

    @contextlib.contextmanager
    def ending(self, closer: Callable[[], None]) -> Iterator[None]:
        """While the block runs, a stop request calls ``closer`` (from the requesting
        thread). A switch that was already flipped calls it at once."""
        with self._lock:
            flipped = self._requested
            if not flipped:
                self._closers.append(closer)
        if flipped:
            _run(closer)
        try:
            yield
        finally:
            with self._lock:
                if closer in self._closers:
                    self._closers.remove(closer)


def _run(closer: Callable[[], None]) -> None:
    try:
        closer()
    except Exception:  # noqa: BLE001 — the driver ends the turn at its next event anyway
        logger.warning("turn stop: could not end a read early", exc_info=True)


_CURRENT: contextvars.ContextVar[StopSwitch | None] = contextvars.ContextVar(
    "launchpad_turn_stop", default=None)


@contextlib.contextmanager
def bound(switch: StopSwitch) -> Iterator[None]:
    """The switch of the turn this thread drives, for everything the producer opens."""
    token = _CURRENT.set(switch)
    try:
        yield
    finally:
        _CURRENT.reset(token)


@contextlib.contextmanager
def closes(body: Any) -> Iterator[None]:
    """While the block reads ``body`` (a runtime's streaming response), a stop of the turn
    this thread drives ends that read. Nothing to do outside a stoppable turn (`/v1`, an
    evaluation replay, the console's test invoke)."""
    switch = _CURRENT.get()
    if switch is None:
        yield
        return
    with switch.ending(lambda: shut(body)):
        yield


def _socket_of(body: Any) -> socket.socket | None:
    """The connection under a botocore ``StreamingBody`` (urllib3 2.x: the response keeps
    its connection while it streams; the buffered reader under it holds the same socket)."""
    raw = getattr(body, "_raw_stream", body)
    candidates = (
        getattr(getattr(raw, "_connection", None), "sock", None),
        getattr(getattr(getattr(getattr(raw, "_fp", None), "fp", None), "raw", None),
                "_sock", None),
    )
    for candidate in candidates:
        if isinstance(candidate, socket.socket):
            return candidate
    return None


def shut(body: Any) -> None:
    """End a response another thread may be blocked reading. ``close()`` from a second
    thread does not wake a blocked read — it waits for the reader's own lock until the read
    times out (measured: the whole read timeout, with the stop request hanging); shutting
    the socket down wakes it — the reader gets end-of-stream (or the TLS layer's error for
    it) and unwinds on its own thread. The base class's ``shutdown`` is called on purpose:
    a TLS socket's own would also drop the TLS object the reader is inside of."""
    sock = _socket_of(body)
    if sock is not None:
        with contextlib.suppress(OSError):
            socket.socket.shutdown(sock, socket.SHUT_RDWR)
        return
    close = getattr(body, "close", None)
    if callable(close):
        close()
