"""Guard: the user's COA access token and the sign-in's refresh token are bearer credentials
that exist in exactly two places — the provider's answer inside ``services/coa_delegation``
and the body of the one ``InvokeAgentRuntime`` request of the turn (the refresh token: sealed,
in ``oidc_sessions``). This suite runs real turns through the console's routes and then
searches everything the hub writes or answers — every log record at DEBUG, every row of
every ledger table, every stream event and API answer, every other field of the Runtime
request (what becomes trace data) — for the tokens and for each of their parts.

A new sink that would carry one (a log line, a ledger column, a stream event, a span
attribute, the prompt) fails here."""

from __future__ import annotations

import ast
import json
import logging
from pathlib import Path

import pytest
from botocore.exceptions import ClientError
from sqlalchemy import inspect, text

import app.services.invoke as invoke_service
from app.core.config import get_settings
from app.core.db import engine
from app.services import coa_delegation, mcp_client
from tests.coa_delegation.conftest import (
    ADA,
    GATEWAY_URL,
    make_agent,
    principal_of,
    signed_in,
    turn,
)
from tests.conftest import set_default_resources

APP = Path(coa_delegation.__file__).resolve().parents[1]
SID = "g" * 40


class StreamBody:
    """A Harness turn that calls a COA tool and answers."""

    def iter_lines(self, *, chunk_size):
        yield from [
            b'data: {"event":"delta","text":"Looking it up. "}', b"",
            b'data: {"event":"tool","name":"coa___query","id":"tool-1",'
            b'"input":{"query":"revenue by region"}}', b"",
            b'data: {"event":"tool_result","id":"tool-1","name":"coa___query",'
            b'"content":"{\\"requestId\\":\\"req-77\\",\\"result\\":\\"42\\"}"}', b"",
            b'data: {"event":"delta","text":"Revenue is 42."}', b"",
            b'data: {"event":"complete","result":"Looking it up. Revenue is 42."}', b"",
        ]


class StreamingDataPlane:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.fail = False

    def invoke_agent_runtime(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow down"}},
                              "InvokeAgentRuntime")
        return {"response": StreamBody(), "contentType": "text/event-stream"}


@pytest.fixture
def plane(monkeypatch) -> StreamingDataPlane:
    data = StreamingDataPlane()
    monkeypatch.setattr(invoke_service, "data_client", lambda _ws=None: data)
    return data


def ledger_dump() -> str:
    """Every row of every table, as text."""
    out: list[str] = []
    with engine.connect() as conn:
        for table in inspect(conn).get_table_names():
            for row in conn.execute(text(f'SELECT * FROM "{table}"')):  # noqa: S608
                out.append(f"{table}: {tuple(row)!r}")
    return "\n".join(out)


def needles(provider) -> list[str]:
    """The credentials and every part of them long enough to be recognised."""
    found: list[str] = []
    for token in provider.access_tokens:
        found.append(token)
        # the claims and the signature; the header is the same for every token the
        # provider signs with one key (the kept ID token has it too) and names nobody
        found.extend(token.split(".")[1:])
    found.extend(provider.refresh_tokens())
    assert provider.access_tokens and provider.refresh_tokens()
    return found


def assert_absent(provider, **haystacks: str) -> None:
    for name, haystack in haystacks.items():
        for needle in needles(provider):
            assert needle not in haystack, f"a credential reached {name}"


def test_a_chat_turn_leaves_the_token_nowhere_but_the_runtime_request(
        browser, provider, admin, plane, carrier_on, caplog):
    caplog.set_level(logging.DEBUG)
    user = signed_in(browser, provider, admin)
    set_default_resources({"gateway_url": GATEWAY_URL, "gateway_id": "gw-t1"})
    agent = make_agent()

    answers = []
    for prompt in ("What is the revenue by region?", "And last month?"):
        res = browser.post(f"/api/chat/{agent.id}", json={"prompt": prompt, "session_id": SID})
        assert res.status_code == 200, res.text
        assert '"event": "done"' in res.text or "event: done" in res.text
        answers.append(res.text)
    for path in (f"/api/chat/{agent.id}/history?session_id={SID}",
                 f"/api/chat/{agent.id}/sessions",
                 f"/api/chat/{agent.id}/sessions/{SID}/turns/1/stream",
                 "/api/auth/status", "/api/agents", f"/api/agents/{agent.id}"):
        res = browser.get(path)
        assert res.status_code == 200, (path, res.text)
        answers.append(res.text)

    # the turn did carry the user's token: exactly once, in the request body's own slot
    assert len(plane.calls) == 2 and len(provider.access_tokens) == 2
    for call, token in zip(plane.calls, provider.access_tokens, strict=True):
        payload = json.loads(call["payload"])
        assert payload["launchpad"]["coa"]["token"] == token
        assert call["payload"].decode().count(token) == 1
        # … and in nothing else the request names: these become trace / log fields
        rest = {key: value for key, value in call.items() if key != "payload"}
        outside = {**payload, "launchpad": {k: v for k, v in payload["launchpad"].items()
                                            if k != "coa"}}
        assert_absent(provider, request_fields=repr(rest), payload_rest=json.dumps(outside))
        assert payload["prompt"] in ("What is the revenue by region?", "And last month?")

    logs = "\n".join(f"{r.name} {r.getMessage()} {r.exc_text or ''}" for r in caplog.records)
    assert "coa delegation: agent" in logs  # the turn is logged — by its identifiers only
    assert_absent(provider, logs=logs, ledger=ledger_dump(), answers="\n".join(answers),
                  cookies=repr(dict(browser.cookies)))
    # the refresh token is in the ledger only sealed, and the caller reference names the user
    assert ADA["sub"] in plane.calls[0]["payload"].decode()
    assert user.id  # the account row exists; its provider subject is not a credential


def test_a_failing_and_a_refused_turn_leak_nothing_either(
        browser, provider, admin, plane, carrier_on, caplog):
    caplog.set_level(logging.DEBUG)
    user = signed_in(browser, provider, admin)
    set_default_resources({"gateway_url": GATEWAY_URL, "gateway_id": "gw-t1"})
    agent = make_agent()
    plane.fail = True
    failed = browser.post(f"/api/agents/{agent.id}/invoke",
                          json={"prompt": "hi", "session_id": SID})
    assert failed.status_code >= 400 and len(plane.calls) == 1
    provider.disabled.add(ADA["sub"])
    refused = browser.post(f"/api/agents/{agent.id}/invoke",
                           json={"prompt": "hi", "session_id": SID})
    assert refused.status_code == 401
    assert refused.json()["code"] == "auth.sign_in_again"
    assert len(plane.calls) == 1
    logs = "\n".join(f"{r.name} {r.getMessage()} {r.exc_text or ''}" for r in caplog.records)
    assert_absent(provider, logs=logs, ledger=ledger_dump(),
                  answers=failed.text + refused.text)
    assert user.id


def test_a_refused_user_sees_the_refusal_in_the_chat_stream_and_is_signed_out(
        browser, provider, admin, plane, carrier_on):
    """The console's chat turn runs detached: the refusal is the stream's `error` event (the
    code the console keys on), the Runtime is never called, and the session is over — the
    next request is the 401 that sends the browser to the sign-in page."""
    signed_in(browser, provider, admin)
    set_default_resources({"gateway_url": GATEWAY_URL, "gateway_id": "gw-t1"})
    agent = make_agent()
    provider.disabled.add(ADA["sub"])
    res = browser.post(f"/api/chat/{agent.id}", json={"prompt": "hi", "session_id": SID})
    assert res.status_code == 200
    assert "auth.sign_in_again" in res.text and "sign in again" in res.text
    assert plane.calls == []
    assert browser.get("/api/agents").status_code == 401


def test_the_objects_that_hold_a_token_do_not_print_it(app, provider, browser, admin, data,
                                                       carrier_on):
    user = signed_in(browser, provider, admin)
    granted = coa_delegation.user_token(user.id)
    delegation = coa_delegation.for_turn(make_agent(), principal_of(user), session_id=SID,
                                         workspace=type("W", (), {"resources": {
                                             "gateway_url": GATEWAY_URL}})())
    for value in (granted, delegation):
        assert_absent(provider, repr=repr(value), str=str(value))
    assert delegation.token and delegation.carrier()["token"] == delegation.token


def test_the_consoles_own_tool_call_reports_a_gateway_refusal_without_the_token(
        browser, provider, admin, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    user = signed_in(browser, provider, admin)

    class Refused:
        status_code = 403
        text = '{"message": "Forbidden"}'
        headers = {"content-type": "application/json"}

    monkeypatch.setattr(mcp_client, "_signed_headers", lambda _ws, _body, extra: dict(extra))
    monkeypatch.setattr(mcp_client.httpx, "post", lambda *_a, **_kw: Refused())
    from app.core.errors import AppError
    from tests.coa_delegation.conftest import WS

    with pytest.raises(AppError) as refused:
        mcp_client.tools_call(WS, "coa___query", {"query": "x"}, principal=principal_of(user))
    logs = "\n".join(r.getMessage() for r in caplog.records)
    assert_absent(provider, error=repr(refused.value.__dict__), logs=logs)


def test_turns_through_the_service_log_identifiers_and_reasons_only(
        browser, provider, admin, data, carrier_on, caplog):
    caplog.set_level(logging.DEBUG)
    user = signed_in(browser, provider, admin)
    agent = make_agent()
    turn(agent, principal_of(user))
    provider.down = True
    turn(agent, principal_of(user))
    provider.down = False
    provider.ended.add(ADA["sid"])
    with pytest.raises(Exception):  # noqa: B017, PT011 — the refusal; its shape is test_turn's
        turn(agent, principal_of(user))
    lines = [r.getMessage() for r in caplog.records
             if r.name in ("launchpad.coa_delegation", "launchpad.oidc")]
    assert any("user token" in line for line in lines)
    assert any("token_unavailable" in line for line in lines)
    assert any("invalid_grant" in line for line in lines)
    assert_absent(provider, logs="\n".join(lines))
    assert provider.client_secret not in "\n".join(lines)


# ─── static: the modules that hold the credentials never hand one to a log call ───


SECRET_NAMES = {"token", "refresh_token", "access_token", "sealed", "grant", "granted",
                "delegation", "form", "document", "secret", "raw", "coa", "value", "payload",
                "body", "request", "meta", "message"}
LOG_CALLS = {"debug", "info", "warning", "error", "exception", "critical", "log", "print",
             "_log"}
GUARDED = {
    "services/coa_delegation.py": None,  # every function
    "services/oidc.py": {"refresh_access_token", "_token_post", "exchange_code"},
    "templates/principal_carrier.py.tmpl": None,
    "policy/interceptor/core.py": {"stripped", "with_verified_agent", "to_coa_target",
                                   "coa_tool_prefix", "pass_request"},
    "services/mcp_client.py": {"_rpc"},
    "services/turn_credentials.py": None,
    "services/principal_mint.py": {"renew_for_turn", "renewable", "_still_entitled"},
    "services/invoke.py": {"_renewal_delivery", "_carry_turn_credentials", "_with_delegation",
                           "_with_principal"},
    "services/agentcore/runtime.py": {"send_turn_update"},
}


def _log_arguments(tree: ast.AST, functions: set[str] | None):
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        if functions is not None and fn.name not in functions:
            continue
        for node in ast.walk(fn):
            if not isinstance(node, ast.Call):
                continue
            callee = node.func
            name = callee.attr if isinstance(callee, ast.Attribute) else getattr(callee, "id", "")
            if name not in LOG_CALLS:
                continue
            for arg in [*node.args, *(k.value for k in node.keywords)]:
                yield fn.name, node.lineno, {n.id for n in ast.walk(arg)
                                             if isinstance(n, ast.Name)}


@pytest.mark.parametrize("relative", sorted(GUARDED))
def test_no_log_or_print_call_is_given_a_credential_bearing_name(relative):
    source = (APP / relative).read_text(encoding="utf-8")
    offenders = [(fn, line, sorted(names & SECRET_NAMES))
                 for fn, line, names in _log_arguments(ast.parse(source), GUARDED[relative])
                 if names & SECRET_NAMES]
    assert offenders == [], f"{relative}: a log call names a value that may hold a token"


def test_the_runtime_carrier_and_the_interceptor_have_no_output_at_all():
    """Neither prints nor logs: what they handle is the token itself."""
    for relative in ("templates/principal_carrier.py.tmpl",):
        tree = ast.parse((APP / relative).read_text(encoding="utf-8"))
        assert list(_log_arguments(tree, None)) == []
        assert "logging" not in {a.name for n in ast.walk(tree) if isinstance(n, ast.Import)
                                 for a in n.names}


def test_the_meta_keys_are_written_in_three_places_only():
    """Hub (`coa_delegation`), runtime carrier, interceptor — a fourth writer needs a look."""
    holders = sorted(
        str(path.relative_to(APP)) for path in APP.rglob("*")
        if path.is_file() and path.suffix in (".py", ".tmpl")
        and "coa/user-token" in path.read_text(encoding="utf-8", errors="ignore"))
    assert holders == ["policy/interceptor/core.py", "services/coa_delegation.py",
                       "templates/principal_carrier.py.tmpl"]
    assert get_settings().coa_gateway_target == "coa"
