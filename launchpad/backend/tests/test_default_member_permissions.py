"""A newly approved member is a business user; everything else is granted by name.

Several environments can share one AWS account, so building things there — agents and
the roles they run under, outbound credentials, gateway targets, memories, policies,
billable evaluation runs — is given to a person explicitly, never by default. This file
pins that from the outside, through the same routes the Users console uses:

* the default table: every permission is off except consenting to a tool acting as oneself;
* an account approved without naming permissions holds exactly the defaults, and every
  route behind a permission that is off answers 403 — walked over the WHOLE route table,
  so a route added later is covered without touching this file;
* what such an account may still write is one declared list (`BUSINESS_USER_WRITES`), and
  a write route is either on it or behind `perm:*` / `ADMIN`;
* an explicit grant opens exactly that permission, in the approval itself or later, and
  changing one permission never changes another.

No deploy or AWS call is made: a caller past the gate is recognised by NOT getting
`auth.permission_required` — whatever the handler then says about the dummy ids and the
missing body — and every AWS client is replaced by one that refuses to be built.
"""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from app.core import route_policy
from app.core.config import get_settings
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.main import create_app
from app.routers import auth
from app.services import aws_clients
from app.services import users as users_service
from tests import accounts

ADMIN_CREDS = {"username": "operator", "password": "s3cret-pass"}
PEER = ("127.0.0.1", 4321)
CONSENT = "identity.grant"
OFF = sorted(key for key, on in users_service.PERMISSION_DEFAULTS.items() if not on)
PERM = "perm:"


def _path(path_format: str) -> str:
    """A concrete path for a route: the gate runs before any path or body validation."""
    return re.sub(r"\{[^}]+\}", "x", path_format)


def _routes(permission: str) -> list[tuple[str, str]]:
    """The routes behind exactly this permission."""
    return sorted(key for key, role in route_policy.ROUTE_POLICY.items()
                  if role == PERM + permission)


def _any_of_routes() -> list[tuple[tuple[str, str], tuple[str, ...]]]:
    """The routes a member passes holding ANY ONE of several permissions (the reads
    of the observability, evaluation and memory pages), with those permissions."""
    rows = [(key, route_policy.permission_keys(role))
            for key, role in route_policy.ROUTE_POLICY.items()]
    return sorted((key, keys) for key, keys in rows if len(keys) > 1)


def _refused_any(response, keys: tuple[str, ...]) -> bool:
    body = response.json() if response.headers.get("content-type", "").startswith(
        "application/json") else {}
    detail = body.get("detail") or {}
    return (response.status_code == 403 and body.get("code") == "auth.permission_required"
            and detail.get("any_of") == list(keys) and detail.get("permission") == keys[0])


def _refused(response, permission: str) -> bool:
    body = response.json() if response.headers.get("content-type", "").startswith(
        "application/json") else {}
    return (response.status_code == 403 and body.get("code") == "auth.permission_required"
            and (body.get("detail") or {}).get("permission") == permission)


def _past_the_gate(response) -> bool:
    if response.status_code != 403:
        return True
    return response.json().get("code") != "auth.permission_required"


class _NoAws(RuntimeError):
    """A handler past the gate tried to reach AWS with the walk's dummy input."""


def _no_aws(*_args, **_kwargs):
    raise _NoAws("no AWS in this test")


def _client(app) -> TestClient:
    # a handler that got past the gate may fail on the dummy input in any way it likes
    # (including _NoAws → 500); the walks only ask whether the GATE refused
    return TestClient(app, client=PEER, raise_server_exceptions=False)


@pytest.fixture
def gated_app(monkeypatch):
    monkeypatch.setenv("LAUNCHPAD_AUTH_USERNAME", ADMIN_CREDS["username"])
    monkeypatch.setenv("LAUNCHPAD_AUTH_PASSWORD", ADMIN_CREDS["password"])
    monkeypatch.setattr(aws_clients, "client", _no_aws)
    monkeypatch.setattr(aws_clients, "get_session", _no_aws)
    get_settings.cache_clear()
    yield create_app()
    get_settings.cache_clear()


@pytest.fixture
def admin(gated_app):
    with _client(gated_app) as client:
        assert client.post("/api/auth/login", json=ADMIN_CREDS).status_code == 200
        yield client


def _approve(admin, username: str, **extra):
    """What the approval dialog sends: the status and the workspaces, plus whatever the
    administrator ticked. Returns the PATCH answer."""
    user_id = accounts.first_sign_in(username)
    response = admin.patch(f"/api/users/{user_id}", json={
        "status": "active", "workspace_ids": [DEFAULT_WORKSPACE_ID], **extra})
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture
def newcomer(gated_app, admin):
    """`(client, row)` of an account approved without a word about permissions."""
    row = _approve(admin, "newcomer")
    with _client(gated_app) as client:
        accounts.sign_in(client, "newcomer")
        yield client, row


def _stored(user_id: str):
    db = SessionLocal()
    try:
        return db.get(users_service.User, user_id).permissions
    finally:
        db.close()


# ── the table ────────────────────────────────────────────────────────────────────────


def test_every_permission_is_off_by_default_except_consent():
    assert users_service.PERMISSION_DEFAULTS == {
        "agents.deploy": False, "agents.delete": False,
        "agents.convert": False, "eval.run": False, "identity.manage": False,
        "identity.grant": True, "memory.manage": False, "policy.manage": False,
    }
    assert users_service.AGENT_PERMISSIONS == tuple(users_service.PERMISSION_DEFAULTS)
    # every key the route table uses has a default, and a default is a bool
    used = {key for role in route_policy.ROUTE_POLICY.values()
            for key in route_policy.permission_keys(role)}
    assert used <= set(users_service.PERMISSION_DEFAULTS)
    assert all(isinstance(on, bool) for on in users_service.PERMISSION_DEFAULTS.values())


@pytest.mark.parametrize("stored", [
    None, {}, {"agents.deploy": None}, {"agents.deploy": "true"}, {"agents.deploy": 1},
    {"agents.deploy": "yes", "bogus.key": True},
])
def test_only_a_literal_true_grants(stored):
    """Nothing stored, or anything stored that is not a bool, is the default — off."""
    assert users_service.permission_granted(stored, "agents.deploy") is False
    assert auth.granted_permissions(stored) == frozenset({CONSENT})


def test_a_member_identity_holds_nothing_unless_named_and_an_administrator_everything():
    member = auth.Identity(username="m", role=auth.ROLE_MEMBER)
    assert member.granted == frozenset() and not member.can("agents.deploy")
    named = auth.Identity(username="m", role=auth.ROLE_MEMBER,
                          permissions=frozenset({"eval.run"}))
    assert named.can("eval.run") and not named.can("agents.deploy")
    admin_identity = auth.Identity(username="a", role=auth.ROLE_ADMIN)
    assert admin_identity.granted == frozenset(users_service.AGENT_PERMISSIONS)


# ── a newly approved member ──────────────────────────────────────────────────────────


def test_an_account_approved_without_naming_permissions_is_a_business_user(admin, newcomer):
    client, row = newcomer
    assert row["status"] == "active" and row["role"] == "member"
    assert row["permissions"] == users_service.PERMISSION_DEFAULTS
    listed = next(u for u in admin.get("/api/users").json()["items"] if u["id"] == row["id"])
    assert listed["permissions"] == users_service.PERMISSION_DEFAULTS
    assert client.get("/api/auth/status").json()["permissions"] == [CONSENT]
    assert _stored(row["id"]) is None  # nothing was decided for it, and nothing is stored


def test_a_business_user_is_refused_on_every_route_behind_a_permission_that_is_off(newcomer):
    client, _row = newcomer
    walked = 0
    for permission in OFF:
        for method, path_format in _routes(permission):
            response = client.request(method, _path(path_format))
            assert _refused(response, permission), (method, path_format, response.text)
            walked += 1
    # among them: agents, gateway targets and tools, connections, model
    # providers — and the table is not accidentally empty
    named = {
        ("POST", "/api/agents"),
        ("POST", "/api/identity/gateway-targets"), ("POST", "/api/registry/records"),
        ("POST", "/api/identity/connections/api-key"),
        ("POST", "/api/identity/connections/oauth2"),
        ("POST", "/api/settings/model-providers"),
        ("POST", "/api/settings/model-providers/{provider_id}/credential"),
        ("POST", "/api/knowledge-bases"), ("POST", "/api/memory/resources"),
        ("POST", "/api/policy-engines"), ("POST", "/api/eval/runs"),
        ("POST", "/api/tools/call"), ("POST", "/api/runtime-canaries"),
    }
    gated = {key for permission in OFF for key in _routes(permission)}
    assert named <= gated
    assert walked == len(gated) >= 90


def test_a_business_user_is_refused_on_the_reads_behind_a_permission(newcomer):
    """The observability, evaluation and memory pages' reads (and the policy decisions)
    ask for what the sidebar asks for. A business user is not only spared the menu
    entries: the routes themselves refuse."""
    client, _row = newcomer
    rows = _any_of_routes()
    for (method, path_format), keys in rows:
        assert set(keys) <= set(OFF), (path_format, keys)  # none is on by default
        response = client.request(method, _path(path_format))
        assert _refused_any(response, keys), (method, path_format, response.text)
    by_page = {
        "observability": ("agents.deploy", "eval.run"),
        "eval": ("eval.run", "agents.deploy"),
        "memory": ("memory.manage", "agents.deploy"),
    }
    for page, keys in by_page.items():
        under = [key for key, row_keys in rows if key[1].startswith(f"/api/{page}/")]
        assert under and all(dict(rows)[key] == keys for key in under), page
    named = {
        ("GET", "/api/observability/sessions"), ("GET", "/api/observability/traces"),
        ("GET", "/api/observability/sessions/{session_id}"),
        ("GET", "/api/observability/sessions/{session_id}/transcript"),
        ("GET", "/api/observability/traces/{trace_id}"),
        ("GET", "/api/observability/dashboard"),
        ("POST", "/api/observability/session-previews"),
        ("GET", "/api/memory/events"), ("GET", "/api/memory/records"),
        ("POST", "/api/memory/records/search"),
        ("GET", "/api/eval/runs/{run_id}/results"), ("GET", "/api/eval/datasets"),
        ("GET", "/api/eval/online/{config_id}/results"), ("GET", "/api/eval/log-sessions"),
    }
    assert named <= {key for key, _keys in rows}
    # the one GET behind a single permission; every other gated read takes any of several
    gets_behind_one_key = {key for permission in OFF for key in _routes(permission)
                           if key[0] == "GET"}
    assert gets_behind_one_key == {("GET", "/api/policy-engines/{engine_id}/decisions")}
    assert _refused(client.get("/api/policy-engines/x/decisions"), "policy.manage")


@pytest.mark.parametrize("permission", ["agents.deploy", "eval.run", "memory.manage"])
def test_one_of_its_permissions_opens_a_read_and_another_permission_does_not(
    admin, newcomer, permission
):
    client, row = newcomer
    patched = admin.patch(f"/api/users/{row['id']}", json={"permissions": {permission: True}})
    assert patched.status_code == 200, patched.text
    opened = 0
    for (method, path_format), keys in _any_of_routes():
        response = client.request(method, _path(path_format))
        if permission in keys:
            assert _past_the_gate(response), (method, path_format, response.text)
            opened += 1
        else:
            assert _refused_any(response, keys), (method, path_format, response.text)
    assert opened >= 7


def test_the_chat_pages_own_reads_ask_for_no_permission(newcomer):
    """What a business user's pages read stays `MEMBER`: the chat routes, the trace rail of
    their own conversation, their grants, the workbench figures."""
    for key in (
        ("GET", "/api/traces/{session_id}"), ("GET", "/api/chat/{agent_id}/history"),
        ("GET", "/api/chat/{agent_id}/memory"), ("GET", "/api/chat/{agent_id}/sessions"),
        ("GET", "/api/agents"), ("GET", "/api/overview"), ("GET", "/api/overview/online-quality"),
        ("GET", "/api/identity/grants"), ("GET", "/api/auth/api-credentials"),
        ("GET", "/api/videos"),
    ):
        assert route_policy.ROUTE_POLICY[key] == route_policy.MEMBER, key
    client, _row = newcomer
    assert _past_the_gate(client.get("/api/traces/sess-0000-0001"))


def test_what_a_business_user_may_still_do(newcomer):
    client, _row = newcomer
    # reads (the ones that answer from the ledger alone)
    for path in ("/api/agents", "/api/registry/records", "/api/settings/model-providers"):
        assert client.get(path).status_code == 200, path
    # the declared writes, and the consent permission it holds by default
    for method, path_format in sorted(route_policy.BUSINESS_USER_WRITES):
        if (method, path_format) == ("POST", "/api/auth/logout"):
            continue  # would end the session this loop uses
        response = client.request(method, _path(path_format))
        assert _past_the_gate(response), (method, path_format, response.text)
    for method, path_format in _routes(CONSENT):
        assert _past_the_gate(client.request(method, _path(path_format))), path_format
    assert client.post("/api/auth/logout").status_code == 200


def test_every_write_route_is_a_declared_business_user_action_or_behind_a_gate():
    member_writes = {key for key, role in route_policy.ROUTE_POLICY.items()
                     if role == route_policy.MEMBER and key[0] != "GET"}
    assert member_writes == set(route_policy.BUSINESS_USER_WRITES), (
        "a write route any member can reach must be listed in "
        "route_policy.BUSINESS_USER_WRITES (and justified there), or sit behind a "
        "permission or ADMIN: "
        f"{sorted(member_writes ^ set(route_policy.BUSINESS_USER_WRITES))}"
    )


# ── granting ─────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("permission", OFF)
def test_an_explicit_grant_opens_exactly_that_permission(admin, newcomer, permission):
    client, row = newcomer
    patched = admin.patch(f"/api/users/{row['id']}", json={"permissions": {permission: True}})
    assert patched.status_code == 200, patched.text
    assert patched.json()["permissions"] == {
        **users_service.PERMISSION_DEFAULTS, permission: True}
    # per request, without signing in again
    assert client.get("/api/auth/status").json()["permissions"] == sorted(
        {CONSENT, permission})
    for method, path_format in _routes(permission):
        response = client.request(method, _path(path_format))
        assert _past_the_gate(response), (method, path_format, response.text)
    for other in OFF:
        if other == permission:
            continue
        for method, path_format in _routes(other):
            response = client.request(method, _path(path_format))
            assert _refused(response, other), (method, path_format, response.text)
    # … and taken away again
    admin.patch(f"/api/users/{row['id']}", json={"permissions": {permission: False}})
    for method, path_format in _routes(permission):
        assert _refused(client.request(method, _path(path_format)), permission), path_format


def test_permissions_can_be_granted_in_the_approval_itself(gated_app, admin):
    row = _approve(admin, "builder-from-day-one",
                   permissions={"agents.deploy": True, "identity.manage": True})
    assert row["permissions"] == {
        **users_service.PERMISSION_DEFAULTS, "agents.deploy": True, "identity.manage": True}
    with _client(gated_app) as client:
        accounts.sign_in(client, "builder-from-day-one")
        assert _past_the_gate(client.post("/api/agents"))
        assert _past_the_gate(client.post("/api/settings/model-providers"))
        assert _refused(client.post("/api/eval/runs"), "eval.run")


def test_changing_one_permission_never_changes_another(admin, newcomer):
    """The console toggles one key per PATCH: a PATCH that names one key must not replace
    the whole stored map — taking away B would give A back."""
    _client, row = newcomer
    url = f"/api/users/{row['id']}"
    admin.patch(url, json={"permissions": {"agents.deploy": True}})
    admin.patch(url, json={"permissions": {"eval.run": True}})
    admin.patch(url, json={"permissions": {CONSENT: False}})
    after = admin.patch(url, json={"permissions": {"eval.run": False}}).json()["permissions"]
    assert after == {**users_service.PERMISSION_DEFAULTS,
                     "agents.deploy": True, "eval.run": False, CONSENT: False}
    assert _stored(row["id"]) == {"agents.deploy": True, "eval.run": False, CONSENT: False}
    # a PATCH about something else leaves them all alone
    admin.patch(url, json={"extend_days": 3})
    assert _stored(row["id"]) == {"agents.deploy": True, "eval.run": False, CONSENT: False}


def test_null_forgets_every_choice_and_the_account_is_a_business_user_again(admin, newcomer):
    client, row = newcomer
    url = f"/api/users/{row['id']}"
    admin.patch(url, json={"permissions": dict(accounts.BUILDER)})
    assert _past_the_gate(client.post("/api/agents"))
    reset = admin.patch(url, json={"permissions": None})
    assert reset.json()["permissions"] == users_service.PERMISSION_DEFAULTS
    assert _stored(row["id"]) is None
    assert _refused(client.post("/api/agents"), "agents.deploy")


def test_an_administrator_holds_everything_whatever_is_stored(gated_app, admin):
    row = _approve(admin, "second-admin", role="admin",
                   permissions={"agents.deploy": False})
    assert row["permissions"] == dict.fromkeys(users_service.AGENT_PERMISSIONS, True)
    with _client(gated_app) as client:
        accounts.sign_in(client, "second-admin")
        assert client.get("/api/auth/status").json()["permissions"] == sorted(
            users_service.AGENT_PERMISSIONS)
        assert _past_the_gate(client.post("/api/agents"))
    # the built-in administrator, which has no row at all
    assert admin.get("/api/auth/status").json()["permissions"] == sorted(
        users_service.AGENT_PERMISSIONS)
    assert _past_the_gate(admin.post("/api/agents"))


def test_a_row_whose_column_holds_denials_only_gains_nothing(gated_app, admin):
    """A row whose column holds denials only keeps its denial and is otherwise a business
    user: what the column does not name is never a grant."""
    user_id = accounts.first_sign_in("denials-only")
    accounts.approve("denials-only", permissions=accounts.BUSINESS)
    db = SessionLocal()
    try:
        db.get(users_service.User, user_id).permissions = {"identity.grant": False}
        db.commit()
    finally:
        db.close()
    with _client(gated_app) as client:
        accounts.sign_in(client, "denials-only")
        assert client.get("/api/auth/status").json()["permissions"] == []
        assert _refused(client.post("/api/agents"), "agents.deploy")
        assert _refused(client.post("/api/identity/oauth/complete"), CONSENT)


def test_a_stored_choice_for_a_permission_the_table_does_not_have_is_ignored_and_then_dropped(
    gated_app, admin
):
    """`agents.import` is not a permission. A row that stores it
    keeps working: the stale key opens nothing, shows nowhere, and
    leaves the column at the next change of that account's permissions."""
    user_id = accounts.first_sign_in("builder-1-0-2")
    accounts.approve("builder-1-0-2", permissions=accounts.BUSINESS)
    db = SessionLocal()
    try:
        db.get(users_service.User, user_id).permissions = {
            "agents.deploy": True, "agents.import": True}
        db.commit()
    finally:
        db.close()
    assert "agents.import" not in users_service.PERMISSION_DEFAULTS
    with _client(gated_app) as client:
        accounts.sign_in(client, "builder-1-0-2")
        assert client.get("/api/auth/status").json()["permissions"] == [
            "agents.deploy", CONSENT]
        assert _past_the_gate(client.post("/api/agents"))
    listed = next(u for u in admin.get("/api/users").json()["items"] if u["id"] == user_id)
    assert "agents.import" not in listed["permissions"]
    assert listed["permissions"]["agents.deploy"] is True
    # naming it is refused like any unknown key …
    refused = admin.patch(f"/api/users/{user_id}", json={"permissions": {"agents.import": True}})
    assert refused.status_code == 400, refused.text
    assert refused.json()["code"] == "users.invalid_permissions"
    # … and the next real change rewrites the column without it
    changed = admin.patch(f"/api/users/{user_id}", json={"permissions": {"eval.run": True}})
    assert changed.status_code == 200, changed.text
    assert _stored(user_id) == {"agents.deploy": True, "eval.run": True}
