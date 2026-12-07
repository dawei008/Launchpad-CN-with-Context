"""The built-in administrator is `local-admin`, and `admin` is a person.

The console has one local account, the break-glass administrator from the settings. The
identity provider's first administrator is called `admin` and signs in through unified
sign-in like everyone else. A built-in account called `admin` too would take that name
in the console and the person would become `admin-2`. So:

* the built-in administrator's name is ONE constant, `local-admin`
  (`core.config.BUILTIN_ADMIN_USERNAME`): the default, and the only name a production
  process starts with;
* `admin` is not an alias of it — it does not sign in at the local form;
* the provider's `admin` gets the console account `admin` on its first sign-in, waits for
  approval like any new account, and `local-admin` is who approves it.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core import config
from app.core.config import BUILTIN_ADMIN_USERNAME, Settings, get_settings
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.main import _assert_production_is_authenticated, create_app
from app.services import users as users_service
from tests import accounts

PEER = ("127.0.0.1", 4321)
PASSWORD = accounts.PROD_ADMIN_PASSWORD


def test_the_name_is_one_constant_and_the_default():
    assert BUILTIN_ADMIN_USERNAME == "local-admin"
    assert Settings().auth_username == BUILTIN_ADMIN_USERNAME
    assert Settings.model_fields["auth_username"].default is config.BUILTIN_ADMIN_USERNAME


# ── production accepts no other name ─────────────────────────────────────────────────


@pytest.mark.parametrize("name", ["admin", "operator", "Local-Admin", "local-admin-2", "root"])
def test_a_production_process_does_not_start_under_another_name(name):
    settings = Settings(run_mode="prod", auth_username=name, auth_password=PASSWORD)
    with pytest.raises(RuntimeError, match="built-in administrator is named 'local-admin'") as no:
        _assert_production_is_authenticated(settings)
    assert repr(name) in str(no.value) and "LAUNCHPAD_AUTH_USERNAME" in str(no.value)
    assert PASSWORD not in str(no.value)


def test_a_production_process_starts_under_the_name_and_development_under_any():
    _assert_production_is_authenticated(
        Settings(run_mode="prod", auth_username=BUILTIN_ADMIN_USERNAME, auth_password=PASSWORD))
    _assert_production_is_authenticated(Settings(run_mode="prod", auth_password=PASSWORD))
    # a laptop and this suite may call theirs what they like
    _assert_production_is_authenticated(
        Settings(run_mode="dev", auth_username="operator", auth_password="s3cret-pass"))


def test_the_name_is_checked_before_the_password():
    """Both wrong: the message is about the name, which is the one a host's env file says."""
    settings = Settings(run_mode="prod", auth_username="admin", auth_password="short")
    with pytest.raises(RuntimeError, match="built-in administrator is named"):
        _assert_production_is_authenticated(settings)


def test_the_app_does_not_build_in_production_with_the_built_in_account_named_admin(monkeypatch):
    monkeypatch.setenv("LAUNCHPAD_RUN_MODE", "prod")
    monkeypatch.setenv("LAUNCHPAD_AUTH_USERNAME", "admin")
    monkeypatch.setenv("LAUNCHPAD_AUTH_PASSWORD", PASSWORD)
    get_settings.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="built-in administrator is named 'local-admin'"):
            create_app()
    finally:
        get_settings.cache_clear()


# ── `admin` is not an alias ──────────────────────────────────────────────────────────


@pytest.fixture
def console(monkeypatch):
    """A console whose built-in administrator has the default name (nothing sets it)."""
    monkeypatch.delenv("LAUNCHPAD_AUTH_USERNAME", raising=False)
    monkeypatch.setenv("LAUNCHPAD_AUTH_PASSWORD", PASSWORD)
    get_settings.cache_clear()
    yield create_app()
    get_settings.cache_clear()


def _login(client, username: str, password: str = PASSWORD):
    return client.post("/api/auth/login", json={"username": username, "password": password})


@pytest.mark.parametrize("name", ["admin", "Admin", "local-admin-2", "LOCAL-ADMIN", "localadmin"])
def test_the_local_form_knows_only_local_admin(console, name):
    with TestClient(console, client=PEER) as client:
        refused = _login(client, name)
        assert refused.status_code == 401
        assert refused.json()["code"] == "auth.invalid_credentials"
        assert client.get("/api/auth/status").json()["authenticated"] is False


def test_local_admin_signs_in_and_is_the_account_without_a_row(console):
    with TestClient(console, client=PEER) as client:
        assert _login(client, BUILTIN_ADMIN_USERNAME).status_code == 200
        status = client.get("/api/auth/status").json()
        assert (status["username"], status["role"], status["user_id"]) == (
            "local-admin", "admin", None)
        assert client.get("/api/users").status_code == 200


# ── the provider's `admin` is `admin` in the console ─────────────────────────────────


def _derived(preferred: str, email: str) -> str:
    db = SessionLocal()
    try:
        return users_service.derive_username(db, preferred, email, get_settings())
    finally:
        db.close()


def test_the_providers_admin_keeps_its_name_and_only_the_builtin_name_is_set_aside(console):
    assert _derived("admin", "admin@platform.invalid") == "admin"
    assert _derived("admin@example.org", "admin@example.org") == "admin"
    # the one name that IS set aside: a provider account called like the built-in one
    assert _derived("local-admin", "local-admin@example.org") == "local-admin-2"
    assert _derived("Local-Admin", "x@example.org") == "Local-Admin-2"


def test_the_providers_admin_waits_for_approval_and_local_admin_approves_it(console):
    """The whole first day: `admin` signs in at the provider, the console makes the
    account `admin` (not `admin-2`) and keeps it waiting; `local-admin` approves it; the
    next sign-in is in — as a member until someone says otherwise."""
    user_id = accounts.first_sign_in("admin", "admin@platform.invalid")  # refused: pending
    with (TestClient(console, client=PEER) as local_admin,
          TestClient(console, client=PEER) as person):
        # not in yet, and nobody but the built-in administrator can let it in
        with pytest.raises(Exception) as waiting:
            accounts.sign_in(person, "admin", "admin@platform.invalid")
        assert getattr(waiting.value, "code", "") == "auth.account_pending"
        assert person.get("/api/auth/status").json()["authenticated"] is False

        assert _login(local_admin, BUILTIN_ADMIN_USERNAME).status_code == 200
        listed = local_admin.get("/api/users").json()["items"]
        [row] = [u for u in listed if u["id"] == user_id]
        assert (row["username"], row["status"], row["role"]) == ("admin", "pending", "member")
        assert not [u for u in listed if u["username"] in ("admin-2", BUILTIN_ADMIN_USERNAME)]

        approved = local_admin.patch(f"/api/users/{user_id}", json={
            "status": "active", "workspace_ids": [DEFAULT_WORKSPACE_ID]})
        assert approved.status_code == 200 and approved.json()["username"] == "admin"

        accounts.sign_in(person, "admin", "admin@platform.invalid")
        status = person.get("/api/auth/status").json()
        assert (status["username"], status["role"], status["user_id"]) == (
            "admin", "member", user_id)
        # two different accounts: the person is not the break-glass administrator
        assert person.get("/api/users").status_code == 403
        builtin = local_admin.get("/api/auth/status").json()
        assert (builtin["username"], builtin["user_id"]) == ("local-admin", None)


def test_the_persons_password_at_the_provider_does_not_open_the_local_form(console):
    """`admin` exists as a console account now; the local form still has no `admin`."""
    accounts.first_sign_in("admin", "admin@platform.invalid")
    accounts.approve("admin")
    with TestClient(console, client=PEER) as client:
        assert _login(client, "admin").status_code == 401
        assert _login(client, "admin", "whatever-the-person-chose-0001").status_code == 401


# ── nothing else in the repository calls the built-in administrator `admin` ──────────

REPO = Path(__file__).resolve().parents[3]
# where the name is written down outside the backend: the host's env file, the scripts,
# the end-to-end suites and the two acceptance drivers
NAMED_IN = (
    "launchpad/infra/ec2", "launchpad/scripts", "launchpad/config",
    "launchpad/backend/scripts",
    "launchpad/tests/e2e", "integration", "coa/e2e-cn",
)
CALLS_IT_ADMIN = [
    r"LAUNCHPAD_AUTH_USERNAME=admin\b",
    r"^\s*auth_username:\s*admin\b",
    r"E2E_USERNAME(:-|\s*\?\?\s*\")admin\b",
    r"E2E_CONSOLE_USER=admin\b",
    r"#auth-username\",\s*\"admin\"",
    r"--console-user\",\s*\"admin\"",
    r"--console-user\":\s*\"admin\"",
    r"--console-user admin\b",
    r"CONSOLE_ADMIN_USER\":\s*\"admin\"",
    r"/api/auth/login\",\s*\{\"username\":\s*\"admin\"",
    r"\"admin_username\":\s*\"admin\"",
]
SUFFIXES = {
    ".py", ".sh", ".ts", ".tsx", ".mjs", ".json", ".yaml", ".yml", ".env", ".md", ".example"}


def test_no_script_host_file_or_driver_names_the_builtin_administrator_admin():
    hits = []
    for top in NAMED_IN:
        for path in sorted((REPO / top).rglob("*")):
            if (not path.is_file() or path.suffix not in SUFFIXES
                    or {"node_modules", ".venv", "__pycache__"} & set(path.parts)):
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            for pattern in CALLS_IT_ADMIN:
                for found in re.finditer(pattern, text, flags=re.MULTILINE):
                    line = text.count("\n", 0, found.start()) + 1
                    hits.append(f"{path.relative_to(REPO)}:{line}: {found.group(0)}")
    assert not hits, "the built-in administrator is `local-admin`:\n" + "\n".join(hits)
    # … and the places that must say `local-admin` do
    host = (REPO / "launchpad/infra/ec2/bootstrap-host.sh").read_text()
    assert "printf 'LAUNCHPAD_AUTH_USERNAME=local-admin\\n'" in host
    harness = (REPO / "launchpad/tests/e2e/oidc-local/env.sh").read_text()
    assert "LAUNCHPAD_AUTH_USERNAME=local-admin" in harness
    assert 'IDP_ADMIN_USERNAME="admin"' in harness  # the provider's first administrator
    assert 'BUILTIN_ADMIN_USERNAME = "local-admin"' in (
        REPO / "integration/acceptance/lpcoa_acceptance/items.py").read_text()
    assert 'BUILTIN_ADMIN_USERNAME = "local-admin"' in (
        REPO / "launchpad/tests/e2e/cn/target.ts").read_text()
