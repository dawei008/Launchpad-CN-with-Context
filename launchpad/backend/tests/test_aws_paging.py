"""A listing follows next-page tokens only while they are usable.

A test can hand a listing a ``MagicMock`` as its client. Every answer of a mock is
another mock, so ``page.get("nextToken")`` is truthy on every page: a ``while True`` that
follows the token unchecked never ends, and the mock records every call, so the process
grows until the host freezes.

The calls under test run in the main thread under an interval timer, so a loop that has
not ended in time is interrupted here and reported as a failure instead of running on.
"""

import ast
import signal
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from app.core import paging
from app.core.errors import AppError
from app.deployer import teardown
from app.evaluation import datasets_local, log_streams, telemetry
from app.services import (
    coa_seal,
    gateway_bootstrap,
    identity_gateway_targets,
    identity_providers,
    memory_bootstrap,
    policy_audit,
    workspace_bootstrap,
)
from app.services.agentcore import consent_portal, gateway, runtime
from app.services.strands_eval import sink

LIMIT_S = 2.0


class _StillPaging(BaseException):
    """Raised into the call under test when it outlives ``LIMIT_S``. Not an ``Exception``:
    a broad ``except`` in the code under test must not swallow it."""


def _in_time(call: Callable[[], Any], client: MagicMock | None = None) -> Any:
    """``call()``, interrupted and failed when it has not ended after ``LIMIT_S``."""

    def interrupt(_signum: int, _frame: object) -> None:
        raise _StillPaging

    previous = signal.signal(signal.SIGALRM, interrupt)
    signal.setitimer(signal.ITIMER_REAL, LIMIT_S)
    try:
        return call()
    except _StillPaging:
        pass
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
        if client is not None:
            client.reset_mock()  # a mock keeps every call it was sent: let a red run's go
    pytest.fail(f"still asking for the next page after {LIMIT_S:g} s", pytrace=False)


def _refusal(call: Callable[[], Any]) -> dict[str, Any]:
    with pytest.raises(AppError) as refused:
        call()
    assert (refused.value.code, refused.value.status_code) == ("aws.bad_response", 502)
    return refused.value.detail


def test_list_runtime_endpoints_stops_at_a_client_that_answers_with_mocks() -> None:
    client = MagicMock()
    detail = _refusal(
        lambda: _in_time(lambda: runtime.list_runtime_endpoints(client, "rt-0123456789"), client))
    assert detail == {"operation": None, "reason": "token_not_text", "token_type": "MagicMock"}


# Every listing of the backend that can be called with nothing but its client: the same
# mock, the same answer. The loops inside larger objects are held by the scan at the end.
MOCKED_LISTINGS: dict[str, Callable[[MagicMock], Any]] = {
    "runtime.list_runtimes": runtime.list_runtimes,
    "runtime.list_runtime_versions": lambda c: runtime.list_runtime_versions(c, "rt-1"),
    "runtime.list_runtime_endpoints": lambda c: runtime.list_runtime_endpoints(c, "rt-1"),
    "gateway.list_gateways": gateway.list_gateways,
    "gateway.list_gateway_targets": lambda c: gateway.list_gateway_targets(c, "gw-1"),
    "consent_portal.list_portals": consent_portal.list_portals,
    "gateway_bootstrap.ensure_gateway": lambda c: gateway_bootstrap.ensure_gateway(
        c, role_arn="role", region="cn-northwest-1", name="gw"),
    "identity_gateway_targets._list_summaries":
        lambda c: identity_gateway_targets._list_summaries(c, "gw-1"),
    "identity_providers._paginate":
        lambda c: identity_providers._paginate(c.list_oauth2_credential_providers),
    "workspace_bootstrap._find_gateway": lambda c: workspace_bootstrap._find_gateway(c, "gw"),
    "policy_audit.GatewayDecisionIngester.poll_once":
        lambda c: policy_audit.GatewayDecisionIngester(c, MagicMock(), log_group="g").poll_once(),
    "memory_bootstrap._inline_statements":
        lambda c: memory_bootstrap._inline_statements(c, "role"),
    "coa_seal.list_keys": lambda c: coa_seal.list_keys(c, "bucket", "gw-1", fresh=True),
    "teardown._list_log_groups": lambda c: teardown._list_log_groups(c, "/aws/prefix"),
    "teardown.delete_s3_prefix": lambda c: teardown.delete_s3_prefix(c, "bucket", "prefix/"),
    "datasets_local.SnapshotStore._list_keys":
        lambda c: datasets_local.SnapshotStore(c, "bucket", MagicMock())._list_keys("p/"),
    "log_streams._recent_streams": lambda c: log_streams._recent_streams(c, "group", 0),
    "log_streams.list_log_groups": log_streams.list_log_groups,
}


@pytest.mark.parametrize("name", sorted(MOCKED_LISTINGS))
def test_a_listing_stops_at_a_client_that_answers_with_mocks(name: str) -> None:
    client = MagicMock()
    detail = _refusal(lambda: _in_time(lambda: MOCKED_LISTINGS[name](client), client))
    assert detail["reason"] == "token_not_text"


class _Listing:
    """A client method that answers the given pages in order and keeps what it was asked."""

    def __init__(self, *answers: dict[str, Any]) -> None:
        self.answers = list(answers)
        self.requests: list[dict[str, Any]] = []

    def __call__(self, **request: Any) -> dict[str, Any]:
        self.requests.append(request)
        return self.answers[len(self.requests) - 1]


def test_pages_follows_each_token_to_the_page_without_one() -> None:
    call = _Listing({"items": [1], "nextToken": "a"}, {"items": [2], "nextToken": "b"},
                    {"items": [3]})
    assert [p["items"] for p in paging.pages(call, {"maxResults": 2})] == [[1], [2], [3]]
    assert call.requests == [{"maxResults": 2}, {"maxResults": 2, "nextToken": "a"},
                             {"maxResults": 2, "nextToken": "b"}]


@pytest.mark.parametrize("last", [{}, {"nextToken": None}, {"nextToken": ""}])
def test_a_page_without_a_token_is_the_last_one(last: dict[str, Any]) -> None:
    call = _Listing({"nextToken": "a"}, last)
    assert len(list(paging.pages(call, {}))) == 2


@pytest.mark.parametrize("token", [7, 0, True, False, b"a", ["a"], {"t": "a"}, MagicMock()])
def test_a_token_that_is_not_text_is_refused(token: Any) -> None:
    call = _Listing({"nextToken": token})
    detail = _refusal(lambda: list(paging.pages(call, {})))
    assert detail == {"operation": None, "reason": "token_not_text",
                      "token_type": type(token).__name__}
    assert len(call.requests) == 1


def test_the_token_just_sent_coming_back_is_refused() -> None:
    call = _Listing({"nextToken": "a"}, {"nextToken": "a"})
    assert _refusal(lambda: list(paging.pages(call, {})))["reason"] == "token_repeated"
    assert call.requests == [{}, {"nextToken": "a"}]


def test_a_listing_that_never_ends_is_refused_after_the_page_limit() -> None:
    asked: list[dict[str, Any]] = []

    def list_things(**request: Any) -> dict[str, Any]:
        asked.append(request)
        return {"nextToken": f"t{len(asked)}"}

    detail = _refusal(lambda: list(paging.pages(list_things, {}, max_pages=5)))
    assert detail == {"operation": "list_things", "reason": "too_many_pages", "max_pages": 5}
    assert len(asked) == 5


def test_s3_and_iam_listings_send_their_token_under_its_own_name() -> None:
    s3 = _Listing({"IsTruncated": True, "NextContinuationToken": "a"}, {"IsTruncated": False})
    assert len(list(paging.pages(s3, {"Bucket": "b"}, **paging.S3_LIST))) == 2
    assert s3.requests[1] == {"Bucket": "b", "ContinuationToken": "a"}
    iam = _Listing({"IsTruncated": True, "Marker": "m"}, {})
    pages = paging.pages(iam, {"RoleName": "r"}, send="Marker", read="Marker", more="IsTruncated")
    assert len(list(pages)) == 2
    assert iam.requests[1] == {"RoleName": "r", "Marker": "m"}


def test_a_page_that_says_it_is_complete_is_the_last_one_whatever_token_it_carries() -> None:
    s3 = _Listing({"IsTruncated": False, "NextContinuationToken": "a"})
    assert len(list(paging.pages(s3, {}, **paging.S3_LIST))) == 1


def test_a_page_that_says_more_follow_and_names_no_token_is_refused() -> None:
    s3 = _Listing({"IsTruncated": True})
    detail = _refusal(lambda: list(paging.pages(s3, {}, **paging.S3_LIST)))
    assert detail["reason"] == "token_missing"


def test_leaving_the_loop_asks_for_nothing_more() -> None:
    call = _Listing({"items": ["wanted"], "nextToken": "a"}, {"items": []})
    for page in paging.pages(call, {}):
        if "wanted" in page["items"]:
            break
    assert len(call.requests) == 1


# ---- the listings the evaluation worker's zip carries ----
#
# `services/strands_eval/sink.py` and `evaluation/telemetry.py` ship byte for byte in the
# worker's zip (`app/templates/eval_worker`), which has no `app` package: they cannot use
# `paging.pages`, so each applies the same three rules itself and raises a plain RuntimeError.


def _stopped(call: Callable[[], Any]) -> str:
    with pytest.raises(RuntimeError) as stopped:
        call()
    assert type(stopped.value) is RuntimeError
    return str(stopped.value)


class _Endless:
    """A client method whose every answer names a next page; it counts, it keeps nothing."""

    def __init__(self, key: str, token: Callable[[int], Any]) -> None:
        self.key, self.token, self.asked = key, token, 0

    def __call__(self, **_request: Any) -> dict[str, Any]:
        self.asked += 1
        return {self.key: self.token(self.asked)}


def _s3_store(list_objects_v2: Any) -> sink.S3Store:
    client = MagicMock()
    client.list_objects_v2 = list_objects_v2
    return sink.S3Store(client, "bucket")


def test_the_job_store_listing_stops_at_a_client_that_answers_with_mocks() -> None:
    client = MagicMock()
    assert "not text" in _stopped(
        lambda: _in_time(lambda: sink.S3Store(client, "bucket").list("evaluations/j/"), client))


def test_the_job_store_listing_follows_each_token_to_the_page_without_one() -> None:
    call = _Listing({"Contents": [{"Key": "b"}], "NextContinuationToken": "t1"},
                    {"Contents": [{"Key": "a"}], "NextContinuationToken": "t2"},
                    {"Contents": [{"Key": "c"}]})
    assert _s3_store(call).list("p/") == ["a", "b", "c"]
    assert call.requests == [{"Bucket": "bucket", "Prefix": "p/"},
                             {"Bucket": "bucket", "Prefix": "p/", "ContinuationToken": "t1"},
                             {"Bucket": "bucket", "Prefix": "p/", "ContinuationToken": "t2"}]


@pytest.mark.parametrize("last", [{}, {"NextContinuationToken": None},
                                  {"NextContinuationToken": ""}])
def test_the_job_store_listing_ends_at_a_page_without_a_token(last: dict[str, Any]) -> None:
    call = _Listing({"Contents": [{"Key": "a"}], "NextContinuationToken": "t1"}, last)
    assert _s3_store(call).list("p/") == ["a"]


@pytest.mark.parametrize("token", [7, 0, True, False, b"a", ["a"], {"t": "a"}])
def test_the_job_store_listing_refuses_a_token_that_is_not_text(token: Any) -> None:
    call = _Endless("NextContinuationToken", lambda _n: token)
    assert "not text" in _stopped(lambda: _in_time(lambda: _s3_store(call).list("p/")))
    assert call.asked == 1


def test_the_job_store_listing_refuses_the_token_it_just_sent() -> None:
    call = _Endless("NextContinuationToken", lambda _n: "same")
    assert "again" in _stopped(lambda: _in_time(lambda: _s3_store(call).list("p/")))
    assert call.asked == 2


def test_the_job_store_listing_stops_after_its_page_limit(monkeypatch: Any) -> None:
    monkeypatch.setattr(sink, "_MAX_PAGES", 5, raising=False)
    call = _Endless("NextContinuationToken", lambda n: f"t{n}")
    assert "5 pages" in _stopped(lambda: _in_time(lambda: _s3_store(call).list("p/")))
    assert call.asked == 5


def _session_events(filter_log_events: Any) -> list[dict[str, Any]]:
    client = MagicMock()
    client.filter_log_events = filter_log_events
    return telemetry._filter_events(client, log_group="g", session_id="s", start_time_ms=None)


def test_the_session_event_listing_stops_at_a_client_that_answers_with_mocks() -> None:
    client = MagicMock()
    assert "not text" in _stopped(lambda: _in_time(lambda: telemetry._filter_events(
        client, log_group="g", session_id="s", start_time_ms=None), client))


def test_the_session_event_listing_follows_each_token_to_the_page_without_one() -> None:
    call = _Listing({"events": [{"n": 1}], "nextToken": "t1"}, {"events": [], "nextToken": "t2"},
                    {"events": [{"n": 2}]})
    assert _session_events(call) == [{"n": 1}, {"n": 2}]
    base = {"logGroupName": "g", "filterPattern": '"s"', "limit": 10_000}
    assert call.requests == [base, {**base, "nextToken": "t1"}, {**base, "nextToken": "t2"}]


@pytest.mark.parametrize("last", [{}, {"nextToken": None}, {"nextToken": ""}])
def test_the_session_event_listing_ends_at_a_page_without_a_token(last: dict[str, Any]) -> None:
    call = _Listing({"events": [{"n": 1}], "nextToken": "t1"}, last)
    assert _session_events(call) == [{"n": 1}]


@pytest.mark.parametrize("token", [7, 0, True, False, b"a", ["a"], {"t": "a"}])
def test_the_session_event_listing_refuses_a_token_that_is_not_text(token: Any) -> None:
    call = _Endless("nextToken", lambda _n: token)
    assert "not text" in _stopped(lambda: _in_time(lambda: _session_events(call)))
    assert call.asked == 1


def test_the_session_event_listing_refuses_the_token_it_just_sent() -> None:
    call = _Endless("nextToken", lambda _n: "same")
    assert "again" in _stopped(lambda: _in_time(lambda: _session_events(call)))
    assert call.asked == 2


def test_the_session_event_listing_stops_after_its_page_limit(monkeypatch: Any) -> None:
    monkeypatch.setattr(telemetry, "_MAX_PAGES", 5, raising=False)
    call = _Endless("nextToken", lambda n: f"t{n}")
    assert "5 pages" in _stopped(lambda: _in_time(lambda: _session_events(call)))
    assert call.asked == 5


TOKEN_NAMES = {"nextToken", "NextToken", "NextContinuationToken", "ContinuationToken",
               "Marker", "NextMarker", "nextForwardToken", "LastEvaluatedKey", "PaginationToken"}


def test_no_loop_in_the_backend_follows_a_next_page_token_by_hand() -> None:
    """A `while` loop that names a next-page token is the loop `paging.pages` replaces.
    Nothing is exempt: the worker's two listings count their pages in a `for`."""
    app = Path(paging.__file__).resolve().parents[1]
    found = set()
    for path in sorted(app.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for function in ast.walk(tree):
            if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for loop in ast.walk(function):
                if isinstance(loop, ast.While) and TOKEN_NAMES & {
                    node.value for node in ast.walk(loop)
                    if isinstance(node, ast.Constant) and isinstance(node.value, str)
                }:
                    found.add((path.relative_to(app).as_posix(), function.name))
    assert found == set()
