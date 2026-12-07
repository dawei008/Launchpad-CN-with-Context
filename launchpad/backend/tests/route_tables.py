"""The suite builds a router's table of routes under a lock, as the server's one loop does.

FastAPI builds the table of an included router when the first request reaches that router
(`fastapi.routing._IncludedRouter.effective_candidates`: empty the list, fill it route by
route, then record that it is built), and it does so without a lock. The backend is served
by one event loop, so no two requests are ever inside that code at once. The tests are
different: a `TestClient` call runs the app on an event loop of its own, and a test that
reads from several threads puts several loops on ONE app. Two of them reaching a router
nobody has visited yet can then interleave — the second empties the list the first is
filling, the first records it as built — and a request is matched against a table that
lacks routes: an existing route answers the router's own `404 Not Found`.

`serialize()` wraps the two lazy builders in one re-entrant lock for the test process. A
second thread then waits for the table and reads it whole. It changes nothing a single
thread sees. `tests/test_first_requests_from_two_threads.py` holds both sides: the forced
interleaving answers 404 without the lock, and with it the second request waits.
"""

import threading
from collections.abc import Callable
from typing import Any

from fastapi import routing

# The class that keeps an included router's table. A FastAPI without it resolves the
# routes when the router is included, and there is nothing to serialize.
INCLUDED_ROUTER: type | None = getattr(routing, "_IncludedRouter", None)
LAZY_BUILDERS = ("effective_candidates", "effective_low_priority_routes")
# the framework's own functions, for the test that shows what happens without the lock
ORIGINAL: dict[str, Callable[..., Any]] = {}

_LOCK = threading.RLock()  # re-entrant: a router's table is built from its children's


def serialize() -> None:
    """Build every included router's table under one lock. Idempotent. A FastAPI that has
    the class but not these builders fails here, at the start of the run, by name."""
    if INCLUDED_ROUTER is None or ORIGINAL:
        return
    for name in LAZY_BUILDERS:
        ORIGINAL[name] = getattr(INCLUDED_ROUTER, name)
    for name, build in ORIGINAL.items():
        setattr(INCLUDED_ROUTER, name, _locked(build))


def _locked(build: Callable[..., Any]) -> Callable[..., Any]:
    def one_at_a_time(self: Any) -> Any:
        with _LOCK:
            return build(self)

    one_at_a_time.__name__ = build.__name__
    one_at_a_time.__doc__ = build.__doc__
    return one_at_a_time
