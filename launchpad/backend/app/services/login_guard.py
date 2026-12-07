"""In-process protection for the built-in administrator's sign-in and the `/v1` credential
check.

The console sits behind the open NLB. Everyone except the built-in administrator signs in
at the identity provider, which runs its own brute-force protection; the one password this
process checks is the administrator's (`POST /api/auth/login`). In production that
password must be a generated secret (`core.config.admin_password_problem`, enforced when
the process starts), so guessing it is hopeless at any rate; the window below caps the
rate all the same. What there is is coarse and in-memory (one uvicorn worker, SQLite
ledger, no Redis — a restart clears it, which is documented):

* **Per-source-IP sliding window of failed sign-ins**, checked BEFORE the password. Once a
  source has `auth_login_ip_limit` failures inside `auth_login_ip_window_seconds`
  (20 in 5 minutes), every further attempt from it — the correct password included — is
  429 `auth.rate_limited` until the oldest failure leaves the window. Refused attempts are
  not counted, so the wait never grows. A source therefore gets at most 20 guesses per
  5 minutes whatever it sends.
* **No per-NAME lock.** The administrator is the break-glass account; a lock on the name
  would let anyone keep the operator out from anywhere.

What the source is: the transport peer uvicorn reports. With `--proxy-headers
--forwarded-allow-ips=127.0.0.1` (the systemd unit) nginx's `X-Forwarded-For` is honoured,
so on the host's own address (the EIP, open to `AllowedCidr` only) it is the real client;
behind the NLB (client-IP preservation OFF) it is the NLB's private address, shared by
every caller. Consequence, accepted: someone on the internet can keep the NLB's bucket
tripped and so keep the built-in administrator from signing in THROUGH THE NLB. The
operator's way in is then the host's own address, where they are their own source; the
identity-provider sign-in of everyone else is not affected at all.

The `/v1` credential window is the same class but is consulted only after an invalid
credential (or an unknown pairing device code): each is 256 random bits and a valid one is
never refused.

Each window trip is written to the journal (logger `launchpad.auth`, WARNING) with the
counters and the peer — never any password material. Memory is bounded: stale entries are
pruned on every write and the maps are capped.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections import deque

from fastapi import Request

from app.core.config import Settings, get_settings
from app.core.errors import AppError

logger = logging.getLogger("launchpad.auth")

CODE_RATE_LIMITED = "auth.rate_limited"

# Hard caps on tracked keys so a flood of random usernames / spoofed peers cannot
# grow the maps without bound; the oldest entries are evicted first.
_MAX_TRACKED = 10_000

def peer_address(request: Request) -> str:
    """The transport peer, or a stable placeholder for peer-less transports."""
    client = request.client
    if client is None or not client.host:
        return "-"
    return str(client.host)


def _retry_after_header(seconds: int) -> dict[str, str]:
    return {"Retry-After": str(max(1, int(seconds)))}


def rate_limited_error(retry_after: int, *, what: str = "sign-in") -> AppError:
    seconds = max(1, int(retry_after))
    return AppError(
        CODE_RATE_LIMITED,
        f"Too many failed {what} attempts from this address. Try again in {seconds} seconds.",
        {"retry_after": seconds},
        status_code=429,
        headers=_retry_after_header(seconds),
    )


class SlidingWindow:
    """Failed-attempt timestamps per key; `retry_after` is 0 while under the limit."""

    def __init__(self) -> None:
        self._events: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def _trim(self, key: str, window: float, now: float) -> deque[float]:
        events = self._events.setdefault(key, deque())
        cutoff = now - window
        while events and events[0] <= cutoff:
            events.popleft()
        return events

    def _prune(self, window: float, now: float) -> None:
        cutoff = now - window
        for key in [k for k, ev in self._events.items() if not ev or ev[-1] <= cutoff]:
            del self._events[key]
        while len(self._events) > _MAX_TRACKED:
            oldest = min(self._events, key=lambda k: self._events[k][-1])
            del self._events[oldest]

    def retry_after(self, key: str, limit: int, window: float, now: float | None = None) -> int:
        """Seconds until the oldest counted attempt leaves the window (0 = allowed)."""
        if limit <= 0:
            return 0
        moment = time.time() if now is None else now
        with self._lock:
            events = self._trim(key, window, moment)
            if len(events) < limit:
                if not events:
                    self._events.pop(key, None)
                return 0
            # the attempt that must age out before another one is admitted
            oldest = events[len(events) - limit]
            return max(1, math.ceil(oldest + window - moment))

    def record(self, key: str, limit: int, window: float, now: float | None = None) -> int:
        """Count one failure; returns the count now inside the window."""
        if limit <= 0:
            return 0
        moment = time.time() if now is None else now
        with self._lock:
            events = self._trim(key, window, moment)
            events.append(moment)
            count = len(events)
            if len(self._events) > _MAX_TRACKED:
                self._prune(window, moment)
            return count

    def admit(self, key: str, limit: int, window: float, now: float | None = None) -> int:
        """Count one event unless the window is full: 0 = admitted (and counted), else the
        seconds until the oldest counted event leaves the window. For limits on what is
        ALLOWED (valid calls of one person, pairings one source opens) — check and count
        in one step, so concurrent callers cannot all slip under the limit."""
        if limit <= 0:
            return 0
        moment = time.time() if now is None else now
        with self._lock:
            events = self._trim(key, window, moment)
            if len(events) >= limit:
                return max(1, math.ceil(events[len(events) - limit] + window - moment))
            events.append(moment)
            if len(self._events) > _MAX_TRACKED:
                self._prune(window, moment)
            return 0

    def count(self, key: str, window: float, now: float | None = None) -> int:
        moment = time.time() if now is None else now
        with self._lock:
            return len(self._trim(key, window, moment))

    def reset(self) -> None:
        with self._lock:
            self._events.clear()


# The window behind `POST /api/auth/login` (wrong built-in administrator credentials) ...
login_peers = SlidingWindow()
# ... and the one behind `/v1` credential checks (invalid / missing credentials and unknown
# pairing device codes only).
api_credential_peers = SlidingWindow()
# `services/api_access.py`: valid `/v1` calls per ACCOUNT (the only window here that
# limits what is allowed, so it is keyed by who, never by where from) ...
api_user_calls = SlidingWindow()
# ... pairings one source opens, and wrong pairing codes one signed-in account enters
pairing_code_misses = SlidingWindow()


def login_retry_after(peer: str, settings: Settings | None = None) -> int:
    """The sign-in window's `retry_after` for `peer` (0 = answer the ordinary 401)."""
    current = settings or get_settings()
    return login_peers.retry_after(
        peer, current.auth_login_ip_limit, current.auth_login_ip_window_seconds
    )


def record_login_failure(peer: str, settings: Settings | None = None) -> None:
    current = settings or get_settings()
    count = login_peers.record(
        peer, current.auth_login_ip_limit, current.auth_login_ip_window_seconds
    )
    if count == current.auth_login_ip_limit:
        logger.warning(
            "login rate limit: peer=%s failed_attempts=%d window=%ds",
            peer,
            count,
            current.auth_login_ip_window_seconds,
        )


def api_credential_retry_after(peer: str, settings: Settings | None = None) -> int:
    current = settings or get_settings()
    return api_credential_peers.retry_after(
        peer, current.auth_api_credential_ip_limit, current.auth_api_credential_ip_window_seconds
    )


def record_api_credential_failure(peer: str, settings: Settings | None = None) -> None:
    current = settings or get_settings()
    count = api_credential_peers.record(
        peer, current.auth_api_credential_ip_limit, current.auth_api_credential_ip_window_seconds
    )
    if count == current.auth_api_credential_ip_limit:
        logger.warning(
            "/v1 credential rate limit: peer=%s invalid_attempts=%d window=%ds",
            peer,
            count,
            current.auth_api_credential_ip_window_seconds,
        )


def note_invalid_credential(peer: str, settings: Settings | None = None) -> None:
    """Count one invalid `/v1` credential (an access credential or a pairing's device
    code) against `peer`, for the journal: one WARNING when the window fills
    (`record_api_credential_failure`). It never refuses anybody — the caller answers its
    own 401 / 404, always. A credential and a device code are 256 random bits, so nothing
    is gained by slowing guesses down; and behind the NLB every caller shares one peer
    address, where a window that answered 429 would let anybody who sends a handful of
    made-up credentials hide "your credential ended — pair again" from everybody else."""
    record_api_credential_failure(peer, settings)


def reset() -> None:
    """Forget every counter (tests; the hermetic suite calls this between tests)."""
    login_peers.reset()
    api_credential_peers.reset()
    api_user_calls.reset()
    pairing_code_misses.reset()
