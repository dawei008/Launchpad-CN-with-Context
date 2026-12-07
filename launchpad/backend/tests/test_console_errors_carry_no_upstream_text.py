"""a console route tells its caller nothing AWS wrote.

An AWS failure's message, the STS sentence of a failed role assumption and `str(exc)` of
a botocore / OpenSearch exception name accounts, roles and resources. No console route
answers with them, in the shared envelope, in an envelope of its own or in a per-item
`error` — `POST /api/chat/{agent}/sessions/{sid}/stop`, a business user's to call, included.

The rule is the turn entrances' rule: a platform sentence per code, classification tokens in
`detail` (the console keeps `operation`), the text to the log.
"""

from __future__ import annotations

import ast
import logging
from pathlib import Path

import pytest
from botocore.exceptions import ReadTimeoutError

import app.services.invoke as invoke_service
from app.core.errors import AppError, reported_error
from app.routers import knowledge as knowledge_router
from app.routers.tools import _demo_failure_reason
from app.services import policy_bundle
from app.services.opensearch_http import OpenSearchError
from tests.test_chat_api import make_active_agent
from tests.test_turn_errors_carry_no_upstream_text import (
    AWS_TEXT,
    ENDPOINT,
    ROLE,
    UPSTREAM_MARKS,
    Plane,
    _clean,
    _client_error,
)

BACKEND = Path(__file__).resolve().parents[1]
OS_BODY = ('{"error":{"root_cause":[{"type":"security_exception","reason":"no permissions for '
           f'[indices:data/read/search] and User [name={ROLE}]"}}]}},"status":403}}')


@pytest.fixture
def open_session(client, monkeypatch):
    """An agent with one finished console turn: `(agent_id, session_id)`."""
    monkeypatch.setattr(invoke_service, "data_client", lambda _ws=None: Plane("ok"))
    agent_id = make_active_agent(method="zip_runtime", name="quiet-console")
    sid = "c" * 36
    opened = client.post(f"/api/chat/{agent_id}", json={"prompt": "hi", "session_id": sid})
    assert opened.status_code == 200 and "event: done" in opened.text, opened.text
    return agent_id, sid


def test_session_stop_answers_the_generic_sentence_and_keeps_the_operation(
    client, open_session, monkeypatch, caplog
):
    """One route of them: `StopRuntimeSession` refused by IAM."""
    agent_id, sid = open_session

    def refused(*_a, **_k):
        raise _client_error("AccessDeniedException", "StopRuntimeSession")

    monkeypatch.setattr(invoke_service.rt, "stop_runtime_session", refused)
    with caplog.at_level(logging.INFO, logger="launchpad.errors"):
        res = client.post(f"/api/chat/{agent_id}/sessions/{sid}/stop")
    assert res.status_code == 403, res.text
    _clean(res.text.replace("StopRuntimeSession", ""), "stop")
    assert res.json() == {
        "code": "aws.access_denied", "message": "AWS access denied",
        "detail": {"aws_error_code": "AccessDeniedException",
                   "operation": "StopRuntimeSession"},
    }
    # the operator's copy: what AWS said is in the log
    assert any(AWS_TEXT in record.getMessage() for record in caplog.records), caplog.text


def test_a_failed_role_assumption_answers_the_platforms_hint_on_a_console_route(
    client, open_session, monkeypatch, caplog
):
    agent_id, sid = open_session

    def refused(*_a, **_k):
        raise _client_error("AccessDenied", "AssumeRole")

    monkeypatch.setattr(invoke_service.rt, "stop_runtime_session", refused)
    with caplog.at_level(logging.INFO, logger="launchpad.errors"):
        res = client.post(f"/api/chat/{agent_id}/sessions/{sid}/stop")
    assert res.status_code == 502, res.text
    _clean(res.text, "assume role")
    body = res.json()
    assert (body["code"], body["detail"]) == (
        "workspace.assume_role_failed", {"aws_error_code": "AccessDenied"})
    # the platform's hint — what to check — and nothing STS said
    assert body["message"] == (
        "cannot assume this workspace's role (AccessDenied) — check the spoke role's trust "
        "policy (it must name this hub's role), the workspace's ExternalId (it must match the "
        "stack parameter), and whether either role was recreated."
    )
    assert any(AWS_TEXT in record.getMessage() for record in caplog.records), caplog.text


@pytest.mark.parametrize(
    "failure",
    [OpenSearchError(400, OS_BODY), _client_error("InternalServerException", "Retrieve"),
     RuntimeError(f"pool exhausted for {ENDPOINT}")],
    ids=["opensearch-unmapped", "aws-unmapped", "local"],
)
def test_kb_unavailable_is_a_static_sentence(failure, caplog):
    """`routers/knowledge._guard`: the 502 fallback does not embed `str(exc)` — the raw
    OpenSearch body, botocore's whole sentence."""

    def boom():
        raise failure

    with caplog.at_level(logging.WARNING), pytest.raises(AppError) as told:
        knowledge_router._guard(boom)
    err = told.value
    assert (err.status_code, err.code, err.message) == (
        502, "kb.unavailable", "knowledge base lookup failed")
    assert err.detail["error_type"] == type(failure).__name__
    if not isinstance(failure, RuntimeError):  # a local exception's own text may be told
        _clean(err.message + str(err.detail), "kb.unavailable")
    if isinstance(failure, OpenSearchError):
        assert err.detail["reason"] == "OpenSearchError: HTTP 400"
        _clean(caplog.text, "the log of an OpenSearch failure (a body may quote records)")


class _RefusingS3:
    def put_object(self, **_kw):
        raise _client_error("AccessDenied", "PutObject")

    def get_object(self, **_kw):
        raise _client_error("AccessDenied", "GetObject")


def test_a_bundle_pointer_write_refused_by_s3_names_the_code_not_the_sentence(caplog):
    with caplog.at_level(logging.WARNING, logger="launchpad.errors"), \
            pytest.raises(AppError) as told:
        policy_bundle.advance_gateway_pointer(_RefusingS3(), "bkt", "gw-1", 3)
    err = told.value
    assert (err.status_code, err.code) == (502, "policy.bundle_write_failed")
    _clean(err.message, err.code)
    assert err.message.endswith("ClientError: AccessDenied (GetObject)")
    assert AWS_TEXT in caplog.text


def test_the_browser_demo_reason_never_quotes_an_aws_answer():
    assert _demo_failure_reason(_client_error("AccessDeniedException", "StartBrowserSession")) \
        == "ClientError: AccessDeniedException (StartBrowserSession)"
    assert _demo_failure_reason(ReadTimeoutError(endpoint_url=ENDPOINT)) == "ReadTimeoutError"
    # a socket-level failure is told by its type alone (its text names hosts and ports)
    assert _demo_failure_reason(TimeoutError("navigation timed out")) == "TimeoutError"
    # the browser driver's own error is not an AWS answer: its first line stays readable
    assert _demo_failure_reason(RuntimeError("Page.goto: net::ERR_NAME_NOT_RESOLVED\n  at …")) \
        == "RuntimeError: Page.goto: net::ERR_NAME_NOT_RESOLVED"


def test_reported_error_gives_the_line_and_logs_what_was_said(caplog):
    with caplog.at_level(logging.WARNING, logger="launchpad.errors"):
        line = reported_error(_client_error("AccessDenied", "PutObject"), "unit: write failed")
        os_line = reported_error(OpenSearchError(403, OS_BODY), "unit: search failed")
    assert line == "ClientError: AccessDenied (PutObject)"
    assert os_line == "OpenSearchError: HTTP 403"
    aws_record, os_record = caplog.records
    assert "unit: write failed" in aws_record.getMessage() and AWS_TEXT in aws_record.getMessage()
    assert os_record.getMessage() == "unit: search failed: OpenSearchError: HTTP 403"


# ─── the guard: no route builds an answer from the text of a broad exception ───────────────

BROAD = {"Exception", "BaseException", "ClientError", "BotoCoreError", "OpenSearchError"}
ROUTE_FILES = sorted(
    [*(BACKEND / "app" / "routers").glob("*.py"),
     *(BACKEND / "app" / "evaluation").glob("*routers.py"),
     *(BACKEND / "app" / "optimization").glob("*routers.py")]
)
#: `file:function` → why the exception's text may be told there. Empty on purpose.
ALLOWED: dict[str, str] = {}


def _caught(handler: ast.ExceptHandler) -> set[str]:
    node = handler.type
    items = node.elts if isinstance(node, ast.Tuple) else [node] if node is not None else []
    names = set()
    for item in items:
        names.add(item.attr if isinstance(item, ast.Attribute) else getattr(item, "id", "?"))
    return names or {"BaseException"}


def _quotes(node: ast.AST, name: str) -> bool:
    """`str(<name>)` or an f-string / `%` / `+` expression that formats `<name>` itself."""
    for sub in ast.walk(node):
        if isinstance(sub, ast.FormattedValue) and isinstance(sub.value, ast.Name) \
                and sub.value.id == name:
            return True
        if isinstance(sub, ast.Call) and getattr(sub.func, "id", "") in ("str", "repr") \
                and sub.args and isinstance(sub.args[0], ast.Name) and sub.args[0].id == name:
            return True
    return False


def _offenders() -> list[str]:
    found = []
    for path in ROUTE_FILES:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for func in ast.walk(tree):
            if not isinstance(func, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for handler in ast.walk(func):
                if not isinstance(handler, ast.ExceptHandler) or not handler.name:
                    continue
                if not _caught(handler) & BROAD:
                    continue
                for stmt in handler.body:
                    for node in ast.walk(stmt):
                        # an answer: a raised AppError, a returned / appended / assigned value
                        told = isinstance(node, ast.Raise | ast.Return | ast.Assign | ast.Expr)
                        if told and _quotes(node, handler.name) and not _is_log(node):
                            found.append(f"{path.relative_to(BACKEND)}:{func.name}")
    return sorted(set(found))


def _is_log(node: ast.AST) -> bool:
    call = getattr(node, "value", None)
    func = getattr(call, "func", None)
    owner = getattr(getattr(func, "value", None), "id", "")
    return isinstance(call, ast.Call) and owner in ("logger", "logging", "log")


def test_no_route_builds_an_answer_from_the_text_of_a_broad_exception():
    """A handler that catches `Exception` / `ClientError` / `BotoCoreError` /
    `OpenSearchError` in a route module may log `exc`, re-raise it or pass it to
    `reported_error` — it may not format it into what the route answers. (A handler for the
    platform's own narrow exceptions — `ValueError`, a validation error — is not looked at:
    that text is the platform's.)"""
    offenders = [o for o in _offenders() if o not in ALLOWED]
    assert offenders == [], offenders
    assert not set(ALLOWED) - set(_offenders()), "an ALLOWED entry no longer applies"


def test_the_marks_this_file_looks_for_are_the_turn_entrances_marks():
    assert "arn:aws" in UPSTREAM_MARKS and "is not authorized" in UPSTREAM_MARKS
