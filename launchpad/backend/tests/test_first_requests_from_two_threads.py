"""Two threads make the first request to a router at the same moment (`tests/route_tables.py`).

The interleaving is forced, not waited for: the first thread stops in the middle of building
the agents router's table, the second arrives. Without the suite's lock the first request,
`GET /api/agents`, is answered `404 Not Found` by the router. With it the second request
waits and both are answered.
"""

import threading

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.routers.agents import router as agents_router
from tests import route_tables

pytestmark = pytest.mark.skipif(
    route_tables.INCLUDED_ROUTER is None,
    reason="this FastAPI resolves an included router's routes when the router is included",
)

WAIT_S = 30.0
LIST = "/api/agents"


def _list_route_position() -> int:
    """Where `GET /api/agents` stands among the agents router's routes."""
    return next(i for i, route in enumerate(agents_router.routes)
                if getattr(route, "path", "") == LIST
                and "GET" in (getattr(route, "methods", None) or ()))


class Build:
    """Stops the FIRST thread that builds the agents router's table once it has added the
    list route and one more; counts what any other thread builds of that table."""

    def __init__(self, monkeypatch, *, hold_the_second: bool):
        self.first: int | None = None
        self.first_calls = 0
        self.others = 0
        self.stop_at = _list_route_position() + 3   # the list route and one more are in
        assert self.stop_at <= len(agents_router.routes), "the list route is too near the end"
        self.first_stopped = threading.Event()
        self.first_may_go = threading.Event()
        self.second_emptied = threading.Event()
        self.second_may_go = threading.Event()
        self.hold_the_second = hold_the_second
        real = route_tables.INCLUDED_ROUTER._build_effective_context
        build = self

        def stepped(router, route):
            if router.original_router is agents_router:
                me = threading.get_ident()
                if build.first is None:
                    build.first = me
                if me == build.first:
                    build.first_calls += 1
                    if build.first_calls == build.stop_at:
                        build.first_stopped.set()
                        assert build.first_may_go.wait(WAIT_S)
                else:
                    build.others += 1
                    if build.hold_the_second and not build.second_emptied.is_set():
                        # the second thread is here only after it emptied the list
                        build.second_emptied.set()
                        assert build.second_may_go.wait(WAIT_S)
            return real(router, route)

        monkeypatch.setattr(route_tables.INCLUDED_ROUTER, "_build_effective_context", stepped)


class Request:
    """`GET /api/agents` from a thread of its own."""

    def __init__(self, app):
        self.answer: tuple[int, str] | None = None
        self.done = threading.Event()
        self._client = TestClient(app)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            res = self._client.get(LIST)
            self.answer = (res.status_code, res.json().get("code", ""))
        finally:
            self.done.set()

    def status(self) -> int:
        assert self.done.wait(WAIT_S), "the request was never answered"
        assert self.answer is not None
        return self.answer[0]


def test_a_second_first_request_waits_for_the_table_and_both_are_answered(monkeypatch):
    app = create_app()
    build = Build(monkeypatch, hold_the_second=False)
    first = Request(app)
    assert build.first_stopped.wait(WAIT_S)
    second = Request(app)
    try:
        # the table is half built: the second request is not answered from it …
        assert not second.done.wait(0.5), second.answer
        # … and does not start a table of its own beside the first one
        assert build.others == 0
    finally:
        build.first_may_go.set()
    assert first.status() == 200 and second.status() == 200
    assert build.others == 0   # built once, by the first; the second read it whole


def test_without_the_lock_the_first_request_is_matched_against_half_a_table(monkeypatch):
    """What the lock is for. The framework's own builders, the same two requests: the second
    empties the list the first is filling, the first records the table as built and is
    answered `404 Not Found` for a route that exists.

    If this test fails after a FastAPI upgrade because the first request is answered 200,
    the framework builds its tables safely now: remove `tests/route_tables.py`, its call in
    `tests/conftest.py` and this file."""
    for name, original in route_tables.ORIGINAL.items():
        monkeypatch.setattr(route_tables.INCLUDED_ROUTER, name, original)
    app = create_app()
    build = Build(monkeypatch, hold_the_second=True)
    first = Request(app)
    assert build.first_stopped.wait(WAIT_S)
    second = Request(app)
    try:
        assert build.second_emptied.wait(WAIT_S)
        build.first_may_go.set()
        assert first.status() == 404 and first.answer == (404, "http.404")
    finally:
        build.first_may_go.set()
        build.second_may_go.set()
    assert second.status() == 200
