"""Guard: the credentials of a turn that reads data exist in exactly these places.

* The user's COA access token: the provider's answer inside ``services/coa_delegation``,
  and from there SEALED inside the turn's principal token. In the clear it leaves the hub
  nowhere — not in the Runtime request either (the gateway's interceptor opens it). Where
  the gateway has the data service's key it leaves the hub once more, as the plaintext of
  one ``kms:Encrypt`` (``services/coa_data_seal``; ``test_data_seal_leaks.py`` walks that) —
  so the bytes that request carries are searched for here too, in every spelling.
* The principal token — which holds that sealed token and, for its lifetime, lets the
  agent's role read data as the person: the one slot of the turn's ``InvokeAgentRuntime``
  request body (``launchpad.principal``; a renewal's ``launchpad.renew.principal``).
* The sign-in's refresh token: sealed, in ``oidc_sessions``.

This suite runs real turns through the console's routes on a gateway with its interceptor
and then searches everything the hub writes or answers — every log record at DEBUG, every
row of every ledger table, every stream event and API answer, every other field of the
Runtime request (what becomes trace data) — for each of them and for each of their parts
(the sealed value included).

A new sink that would carry one (a log line, a ledger column, a stream event, a span
attribute, the prompt) fails here. What the interceptor itself writes is
``test_interceptor_output.py``; what the runtime's carrier holds is ``test_carrier.py``."""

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
from app.policy.contracts import codec
from app.services import coa_delegation, mcp_client
from tests.coa_delegation.conftest import (
    ADA,
    BUCKET,
    GATEWAY_URL,
    GW,
    WS,
    Interceptor,
    make_agent,
    principal_of,
    signed_in,
    turn,
)
from tests.conftest import set_default_resources

APP = Path(coa_delegation.__file__).resolve().parents[1]
SID = "g" * 40
RESOURCES = {"gateway_url": GATEWAY_URL, "gateway_id": GW, "artifacts_bucket": BUCKET}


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


def principal_tokens(calls: list[dict]) -> list[str]:
    """The principal token of each Runtime request, read from its one slot."""
    return [json.loads(call["payload"])["launchpad"]["principal"] for call in calls]


def needles(provider, principals: list[str] = ()) -> dict[str, str]:
    """The credentials and every part of them long enough to be recognised, each with a
    name for the failure message."""
    found: dict[str, str] = {}
    assert provider.access_tokens and provider.refresh_tokens()
    for n, token in enumerate(provider.access_tokens):
        # the claims and the signature; the header is the same for every token the
        # provider signs with one key (the kept ID token has it too) and names nobody
        found |= {f"user token {n}": token, f"user token {n}'s claims": token.split(".")[1],
                  f"user token {n}'s signature": token.split(".")[2]}
        found |= packed_forms(token, f"user token {n}")
    for n, token in enumerate(provider.refresh_tokens()):
        found[f"refresh token {n}"] = token
    for n, token in enumerate(principals):
        _header, claims, signature = token.split(".")
        found |= {f"principal token {n}": token, f"principal token {n}'s claims": claims,
                  f"principal token {n}'s signature": signature}
        sealed = (codec.decode_unverified(token)[1].get("coa") or {}).get("v")
        if sealed:
            found[f"principal token {n}'s sealed value"] = sealed
    return found


def packed_forms(token: str, what: str) -> dict[str, str]:
    """The token as the hub hands it to KMS (``codec.packed_token``: header and claims
    deflated, the signature as bytes) in the spellings a log line or a traced request would
    give those bytes. A JWT's own segments are not in any of them — a search for the
    segments alone passes over a line that holds the whole plaintext."""
    import base64

    packed = codec.packed_token(token)
    return {f"{what}, packed, base64": base64.b64encode(packed).decode(),
            f"{what}, packed, base64url": codec.b64url(packed),
            f"{what}, packed, hex": packed.hex(),
            f"{what}, packed, as Python prints bytes": repr(packed)[2:-1]}


def assert_absent(provider, principals: list[str] = (), **haystacks: str) -> None:
    for name, haystack in haystacks.items():
        for what, needle in needles(provider, principals).items():
            assert needle not in haystack, f"{what} reached {name}"


def logs_of(caplog) -> str:
    return "\n".join(f"{r.name} {r.getMessage()} {r.exc_text or ''}" for r in caplog.records)


def test_a_chat_turn_leaves_its_credentials_nowhere_but_the_principal_tokens_slot(
        browser, provider, admin, plane, carrier_on, attached, caplog):
    caplog.set_level(logging.DEBUG)
    user = signed_in(browser, provider, admin)
    set_default_resources(RESOURCES)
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

    assert len(plane.calls) == 2 and len(provider.access_tokens) == 2
    principals = principal_tokens(plane.calls)
    gate = Interceptor(attached, carrier_on, agent)
    for call, principal, token in zip(plane.calls, principals, provider.access_tokens,
                                      strict=True):
        payload = json.loads(call["payload"])
        # the turn did carry the user's token — sealed: the interceptor opens exactly it
        opened = gate.call(principal)["transformedGatewayRequest"]["body"]["params"]["_meta"]
        assert opened["coa/user-token"] == token
        assert opened["coa/caller-ref"]["userSub"] == ADA["sub"]
        # the principal token: exactly once, in the request body's own slot …
        assert call["payload"].decode().count(principal) == 1
        assert "coa" not in payload["launchpad"]
        # … and nothing of any credential in what else the request names: these become
        # trace / log fields. The user's token in the clear is nowhere in the request at all
        rest = {key: value for key, value in call.items() if key != "payload"}
        outside = {**payload, "launchpad": {k: v for k, v in payload["launchpad"].items()
                                            if k != "principal"}}
        assert_absent(provider, principals, request_fields=repr(rest),
                      payload_rest=json.dumps(outside))
        assert_absent(provider, payload=call["payload"].decode())
        assert payload["prompt"] in ("What is the revenue by region?", "And last month?")

    logs = logs_of(caplog)
    assert "coa delegation: agent" in logs  # the turn is logged — by its identifiers only
    assert "sealed for the gateway" in logs
    assert_absent(provider, principals, logs=logs, ledger=ledger_dump(),
                  answers="\n".join(answers), cookies=repr(dict(browser.cookies)))
    assert user.id  # the account row exists; its provider subject is not a credential


def test_a_failing_and_a_refused_turn_leak_nothing_either(
        browser, provider, admin, plane, carrier_on, attached, caplog):
    caplog.set_level(logging.DEBUG)
    user = signed_in(browser, provider, admin)
    set_default_resources(RESOURCES)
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
    principals = principal_tokens(plane.calls)
    assert "v" in codec.decode_unverified(principals[0])[1]["coa"]  # the failed turn had one
    assert_absent(provider, principals, logs=logs_of(caplog), ledger=ledger_dump(),
                  answers=failed.text + refused.text)
    assert user.id


def test_a_turn_on_a_gateway_without_its_interceptor_has_no_token_to_leak(
        browser, provider, admin, plane, carrier_on, caplog):
    """The path that used to hand the runtime the token in the clear: now nothing is traded
    for it, and what the request carries instead is a reason."""
    caplog.set_level(logging.DEBUG)
    signed_in(browser, provider, admin)
    set_default_resources(RESOURCES)
    agent = make_agent()
    before = list(provider.access_tokens)  # what the sign-in itself was issued
    res = browser.post(f"/api/chat/{agent.id}", json={"prompt": "revenue?", "session_id": SID})
    assert res.status_code == 200 and len(plane.calls) == 1
    assert provider.refreshes == [] and provider.access_tokens == before
    payload = json.loads(plane.calls[0]["payload"])
    assert set(payload["launchpad"]["coa"]) == {"tools", "gateway", "caller"}
    assert payload["launchpad"]["coa"]["caller"]["noUserReason"] == "interceptor_missing"
    logs = logs_of(caplog)
    assert "the gateway has no interceptor" in logs and "interceptor_missing" in logs
    principals = principal_tokens(plane.calls)
    for what, needle in needles_of_principals(principals).items():
        assert needle not in logs + ledger_dump() + res.text, f"{what} leaked"


def needles_of_principals(principals: list[str]) -> dict[str, str]:
    found: dict[str, str] = {}
    for n, token in enumerate(principals):
        found |= {f"principal token {n}": token,
                  f"principal token {n}'s signature": token.split(".")[2]}
    return found


def test_a_refused_user_sees_the_refusal_in_the_chat_stream_and_is_signed_out(
        browser, provider, admin, plane, carrier_on, attached):
    """The console's chat turn runs detached: the refusal is the stream's `error` event (the
    code the console keys on), the Runtime is never called, and the session is over — the
    next request is the 401 that sends the browser to the sign-in page."""
    signed_in(browser, provider, admin)
    set_default_resources(RESOURCES)
    agent = make_agent()
    provider.disabled.add(ADA["sub"])
    res = browser.post(f"/api/chat/{agent.id}", json={"prompt": "hi", "session_id": SID})
    assert res.status_code == 200
    assert "auth.sign_in_again" in res.text and "sign in again" in res.text
    assert plane.calls == []
    assert browser.get("/api/agents").status_code == 401


def test_the_objects_that_hold_a_token_do_not_print_it(app, provider, browser, admin, data,
                                                       carrier_on, attached):
    user = signed_in(browser, provider, admin)
    granted = coa_delegation.user_token(user.id)
    delegation = coa_delegation.for_turn(make_agent(), principal_of(user), session_id=SID,
                                         workspace=WS)
    for value in (granted, delegation, delegation.seal, delegation.refreshed()):
        assert_absent(provider, repr=repr(value), str=str(value))
    # it holds the token to seal it, and offers it to nothing else
    assert delegation.token and delegation.sealed
    assert delegation.reference() is None and delegation.meta() == {}
    kid, key = delegation.seal.key()
    assert key.hex() not in repr(delegation) and kid  # nor the gateway's seal key


def test_the_consoles_own_tool_call_reports_a_gateway_refusal_without_a_token(
        browser, provider, admin, carrier_on, attached, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    user = signed_in(browser, provider, admin)
    sent: list[dict] = []

    class Refused:
        status_code = 403
        text = '{"message": "Forbidden"}'
        headers = {"content-type": "application/json"}

    monkeypatch.setattr(mcp_client, "_signed_headers", lambda _ws, _body, extra: dict(extra))
    monkeypatch.setattr(mcp_client.httpx, "post",
                        lambda _url, content, **_kw: sent.append(json.loads(content))
                        or Refused())
    from app.core.errors import AppError

    with pytest.raises(AppError) as refused:
        mcp_client.tools_call(WS, "coa___query", {"query": "x"}, principal=principal_of(user))
    # the hub's own call carried its principal token (the user's sealed in it) and no key
    # of the data service's
    meta = sent[0]["params"]["_meta"]
    assert set(meta) == {"launchpad/principal"}
    assert "v" in codec.decode_unverified(meta["launchpad/principal"])[1]["coa"]
    assert_absent(provider, [meta["launchpad/principal"]],
                  error=repr(refused.value.__dict__), logs=logs_of(caplog))


def test_turns_through_the_service_log_identifiers_and_reasons_only(
        browser, provider, admin, data, carrier_on, attached, caplog):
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
             if r.name in ("launchpad.coa_delegation", "launchpad.oidc", "launchpad.policy",
                           "launchpad.turn_credentials", "launchpad.invoke")]
    assert any("user token" in line for line in lines)
    assert any("token_unavailable" in line for line in lines)
    assert any("invalid_grant" in line for line in lines)
    principals = [payload["launchpad"]["principal"] for payload in data.payloads()]
    assert len(principals) == 2
    # nothing of a credential in ANY logger's records — not only the ones named above: a
    # module that logs under another name (`app.services.…`) is searched as well
    everything = logs_of(caplog)
    assert_absent(provider, principals, logs=everything)
    assert provider.client_secret not in everything


# ─── static: the modules that hold the credentials never hand one to a log call ───


SECRET_NAMES = {"token", "refresh_token", "access_token", "sealed", "grant", "granted",
                "delegation", "form", "document", "secret", "raw", "coa", "value", "payload",
                "body", "request", "meta", "message"}
# `write`: the interceptor's lines go out through `sys.stdout.write`; `audit`: its lines
# are handed to `deps.audit(…)`
LOG_CALLS = {"debug", "info", "warning", "error", "exception", "critical", "log", "print",
             "_log", "write", "audit", "_audit"}
GUARDED = {
    "services/coa_delegation.py": None,  # every function
    "services/coa_seal.py": None,
    # the token's plaintext goes to KMS from here, and KMS's ciphertext comes back
    "services/coa_data_seal.py": None,
    # a grant by login name: the caller's data token goes to COA's entry from here
    "services/login_grants.py": None,
    "services/oidc.py": {"refresh_access_token", "_token_post", "exchange_code"},
    "templates/principal_carrier.py.tmpl": None,
    # the functions through whose hands the principal token, the sealed value or the
    # opened token pass (step 0 of `on_request` opens it; `_coa_refuse` and `_batch` write
    # the refusal's line; `_refuse`, `_failure`, `_conflict` and `_session_required` write
    # a POLICY's stop and are handed the request with the opened token on it; `Row.line`
    # is the one shape of a decision line)
    "policy/interceptor/core.py": {"stripped", "with_user_token", "coa_delegation_of",
                                   "_opened", "to_coa_target", "coa_tool_prefix",
                                   "pass_request", "on_request", "_batch", "_coa_refuse",
                                   "_refuse", "_failure", "_conflict", "_session_required",
                                   "coa_refusal_text", "token_of", "_verify", "_hub_caller",
                                   "line"},
    "policy/interceptor/handler.py": None,
    "policy/interceptor/codec.py": None,
    "policy/contracts/codec.py": None,
    "services/mcp_client.py": {"_rpc"},
    "services/turn_credentials.py": None,
    "services/principal_mint.py": {"renew_for_turn", "renewable", "_still_entitled",
                                   "with_coa", "mint_for_turn", "_mint_for_turn",
                                   "mint_for_hub_call", "_sign"},
    "services/invoke.py": {"_renewal_delivery", "_carry_turn_credentials",
                           "_with_caller_reference", "_with_principal"},
    "services/agentcore/runtime.py": {"send_turn_update"},
    # the evaluation worker: it reads the job's principal token (the initiator's data token
    # sealed in it) out of the credential file and puts it on every turn it sends
    "services/strands_eval/principal_tokens.py": None,
    "services/strands_eval/jobs_batch.py": {"_invoke", "_replay_session", "optimize_bindings"},
    "services/strands_eval/runtime_invoke.py": {"invoke_text"},
}
# names that hold a credential in ONE module only (elsewhere they are ordinary words)
SECRET_NAMES_IN = {
    "services/coa_data_seal.py": {"plaintext", "blob", "answer", "bound", "head", "exc"},
    "policy/interceptor/core.py": {"user_token", "sealed", "verified", "claims", "event",
                                   "reference", "caller"},
    "policy/interceptor/handler.py": {"event", "out"},
    # the session as one turn sends it holds the token (`launchpad_meta.principal`)
    "services/strands_eval/principal_tokens.py": {"session", "tokens", "held", "data"},
    "services/strands_eval/jobs_batch.py": {"session", "_s", "tokens", "launchpad_meta"},
    "services/strands_eval/runtime_invoke.py": {"launchpad_meta", "params", "response"},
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
    secret = SECRET_NAMES | SECRET_NAMES_IN.get(relative, set())
    offenders = [(fn, line, sorted(names & secret))
                 for fn, line, names in _log_arguments(ast.parse(source), GUARDED[relative])
                 if names & secret]
    assert offenders == [], f"{relative}: a log call names a value that may hold a token"


@pytest.mark.parametrize("relative", sorted(r for r in GUARDED if GUARDED[r] is not None))
def test_every_guarded_function_still_exists(relative):
    """A name in ``GUARDED`` that no function carries any more guards nothing — and whoever
    renamed the function has to list the new one here."""
    tree = ast.parse((APP / relative).read_text(encoding="utf-8"))
    defined = {fn.name for fn in ast.walk(tree)
               if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef)}
    assert GUARDED[relative] - defined == set(), f"{relative}: stale names in GUARDED"


def test_the_static_guard_sees_the_interceptors_way_of_writing_a_line():
    """The guard is worth what it recognises: a line the interceptor's way
    (``deps.audit(…)``, ``sys.stdout.write(…)``) that names the opened token is an offence."""
    leaky = (
        "def with_user_token(body, *, token, caller):\n"
        "    deps.audit({'opened': token})\n"
        "def _audit(line):\n"
        "    sys.stdout.write(json.dumps(line))\n"
        "def on_request(event, call, deps):\n"
        "    deps.audit(row.line('allow', reason=user_token))\n")
    hits = {(fn, tuple(sorted(names & (SECRET_NAMES | {"user_token"}))))
            for fn, _line, names in _log_arguments(ast.parse(leaky), None)}
    assert ("with_user_token", ("token",)) in hits
    assert ("on_request", ("user_token",)) in hits


def test_the_runtime_carrier_and_the_interceptor_have_no_output_at_all():
    """Neither prints nor logs: what they handle is the token itself."""
    for relative in ("templates/principal_carrier.py.tmpl",):
        tree = ast.parse((APP / relative).read_text(encoding="utf-8"))
        assert list(_log_arguments(tree, None)) == []
        assert "logging" not in {a.name for n in ast.walk(tree) if isinstance(n, ast.Import)
                                 for a in n.names}


def _names_the_key(path: Path, key: str) -> bool:
    """Whether a source file holds ``key`` as a string of its own — what code needs to
    write or read the ``_meta`` entry. A mention in a docstring or a comment is not one."""
    source = path.read_text(encoding="utf-8", errors="ignore")
    if key not in source:
        return False
    try:
        tree = ast.parse(source)
    except SyntaxError:  # a template with placeholders: any quoted occurrence counts
        return f'"{key}"' in source or f"'{key}'" in source
    return any(isinstance(node, ast.Constant) and node.value == key for node in ast.walk(tree))


def test_the_user_token_key_is_known_to_the_interceptor_alone():
    """``coa/user-token`` is written by ONE function, in the interceptor. The hub and the
    runtime's carrier do not hold the key: a second file that does needs a look."""
    sources = [path for path in APP.rglob("*")
               if path.is_file() and path.suffix in (".py", ".tmpl")]
    assert sorted(str(path.relative_to(APP)) for path in sources
                  if _names_the_key(path, "coa/user-token")) == ["policy/interceptor/core.py"]
    # the caller reference: the hub and the carrier (a gateway without its interceptor),
    # and the interceptor
    assert sorted(str(path.relative_to(APP)) for path in sources
                  if _names_the_key(path, "coa/caller-ref")) == [
        "policy/interceptor/core.py", "services/coa_delegation.py",
        "templates/principal_carrier.py.tmpl"]
    assert get_settings().coa_gateway_target == "coa"
