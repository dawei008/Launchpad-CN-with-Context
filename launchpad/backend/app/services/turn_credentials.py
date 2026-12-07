"""The credentials a running turn carries, kept valid for as long as the turn runs.

A turn carries up to two short-lived credentials into the runtime, both good for 15 minutes:
the hub's principal token (who the agent acts for, read by the Gateway's policy interceptor —
``services/principal_mint.py``) and the signed-in user's COA access token
(``services/coa_delegation.py``). A Harness turn may run for an hour, and the runtime cannot
ask the hub for anything. So the hub pushes: while the turn's Runtime call is open,
``kept_fresh`` obtains the next credential ``RENEW_MARGIN_S`` before the carried one expires
and invokes the SAME runtime session with

    payload["launchpad"]["renew"] = {"turn": "<the turn's id>", "principal": "…", "coa": "…"}

(only the credentials that are due). The carrier in the runtime swaps them into the running
turn that id names — the id the turn's own request carried as ``payload["launchpad"]["turn"]``
— answers ``{"launchpad_renewed": true|false}`` and never starts a turn for that request
(``templates/principal_carrier.py.tmpl``).

One loop, one delivery, one retry rule for both credentials; what differs is only how the
next value is had (``Credential.renew``): signing the same claims again, or the refresh
grant at the identity provider. A credential whose owner may not act any more (``Refused``)
is not renewed again and the turn keeps the one it has until that expires. Nothing here logs
a credential.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger("launchpad.turn_credentials")

# payload["launchpad"]["turn"]: the id a turn is known by to its own renewals
TURN_PAYLOAD_KEY = "turn"
# payload["launchpad"]["renew"]: fresh credentials for the turn that is running
RENEW_PAYLOAD_KEY = "renew"
# what the carrier answers to a renewal
RENEWED_ANSWER_KEY = "launchpad_renewed"
# A running turn gets the next credential this long before the one it carries expires (a
# third of the lifetime when that is less): late enough to be rare, early enough for
# several more tries.
RENEW_MARGIN_S = 180.0
# after a credential that could not be had right now, or a renewal the runtime did not take
RENEW_RETRY_S = 20.0
# credentials due within this of each other travel in one renewal
_TOGETHER_S = 1.0


class Refused(Exception):
    """The credential's owner may not act any more: it is never renewed again."""


@dataclass
class Credential:
    """One renewable credential of a turn."""

    name: str  # its key in the renewal ("principal" | "coa")
    label: str  # how a log line names it — never its value
    expires_in: float  # the lifetime of the value the turn started with, seconds
    # the next value and its lifetime; None = cannot be had right now (tried again);
    # raises ``Refused`` when there will be none
    renew: Callable[[], tuple[str, float] | None]


def renew_after(expires_in: float) -> float:
    """Seconds into a credential's life at which the running turn gets the next one."""
    lifetime = max(float(expires_in), 3.0)
    return lifetime - min(RENEW_MARGIN_S, lifetime / 3)


def _next(credential: Credential, turn: str) -> tuple[str, float] | None:
    """``credential.renew()`` with its failures sorted: ``Refused`` propagates."""
    try:
        return credential.renew()
    except Refused:
        raise
    except Exception as exc:  # noqa: BLE001 — a renewal never takes the hub down
        logger.warning("turn %s: the %s could not be renewed (%s)", turn, credential.label,
                       type(exc).__name__)
        return None


def _keep(turn: str, credentials: list[Credential], deliver: Callable[[dict[str, Any]], bool],
          stop: threading.Event) -> None:
    """The renewal loop of one running turn (its own thread), until the turn ends or no
    credential is left to renew."""
    live = {credential.name: credential for credential in credentials}
    due = {name: time.monotonic() + renew_after(c.expires_in) for name, c in live.items()}
    renewals = 0
    while live:
        if stop.wait(max(min(due[name] for name in live) - time.monotonic(), 0.0)):
            return
        now = time.monotonic()
        batch: dict[str, str] = {}
        lifetimes: dict[str, float] = {}
        for name in [name for name in live if due[name] <= now + _TOGETHER_S]:
            try:
                got = _next(live[name], turn)
            except Refused as exc:
                logger.warning("turn %s gets no renewed %s (%s)", turn, live[name].label, exc)
                del live[name]
                continue
            if got is None:
                due[name] = now + RENEW_RETRY_S
                continue
            batch[name], lifetimes[name] = got
        if stop.is_set():
            return
        if not batch:
            continue
        labels = " and ".join(live[name].label for name in batch)
        try:
            taken = deliver({"turn": turn, **batch})
        except Exception as exc:  # noqa: BLE001
            logger.warning("turn %s: renewed %s not delivered (%s)", turn, labels,
                           type(exc).__name__)
            taken = False
        now = time.monotonic()
        if not taken:
            if stop.is_set():
                return
            logger.warning("turn %s did not take the renewed %s", turn, labels)
            for name in batch:
                due[name] = now + RENEW_RETRY_S
            continue
        renewals += 1
        logger.info("turn %s carries a renewed %s (renewal %d)", turn, labels, renewals)
        for name in batch:
            due[name] = now + renew_after(lifetimes[name])


@contextlib.contextmanager
def kept_fresh(turn: str, credentials: list[Credential | None],
               deliver: Callable[[dict[str, Any]], bool]) -> Iterator[None]:
    """Around the Runtime call of a turn: while it runs, each credential it carries is
    replaced before it expires (``deliver`` sends ``{"turn", <name>: <value>, …}`` into the
    running runtime session and says whether the runtime took it). A no-op for a turn that
    carries nothing renewable. Never raises into the turn."""
    carried = [credential for credential in credentials if credential is not None]
    if not carried:
        yield
        return
    stop = threading.Event()
    threading.Thread(target=_keep, args=(turn, carried, deliver, stop),
                     name="turn-credentials", daemon=True).start()
    try:
        yield
    finally:
        stop.set()
