"""Console administrators by the identity provider's group (`services/provider_roles.py`).

A member of the provider's administrators' group is an administrator of the console from
their sign-in on; taken out of the group, a member again. The provider decides, at every
sign-in (the ID token's `groups`) and at every directory check (`get-user`'s groups).

Contract: `docs/cn/interfaces/users-and-ownership.md` §9.8.
"""

from __future__ import annotations

import io
import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.errors import AppError
from app.main import create_app
from app.models.ledger import ApiCredential, ApiPairing, User
from app.services import (
    api_access,
    coa_delegation,
    identity_provider,
    idp_directory,
    oidc,
    provider_roles,
)
from app.services import users as users_service
from tests import oidc_fakes
from tests.api_access.conftest import ask, console_credential, credentials, me, reauth
from tests.oidc_fakes import CLIENT_SECRET, CONSOLE, ISSUER

ADMIN = {"username": "operator", "password": "s3cret-pass"}
# the group by its full path, as the console's ID token and get-user list it
GROUP = "/launchpad-admins"
FUNCTION = "coa3-v3-idp-directory"
BOSS = {
    "sub": "sub-boss", "email": "boss@acme-corp.com", "preferred_username": "boss", "sid": "s-b",
}
ADA = {"sub": "sub-ada", "email": "ada@acme-corp.com", "preferred_username": "ada", "sid": "s-a"}


class Directory:
    """The identity stack's read-only function: who exists, may sign in, and their groups."""

    def __init__(self) -> None:
        self.groups: dict[str, list[str] | None] = {}
        self.asked: list[str] = []
        self.fail: Exception | None = None  # the function cannot be asked
        self.subject: dict[str, str] = {}  # e-mail -> the account's number the answer carries

    def invoke(self, **kwargs):
        if kwargs["FunctionName"].endswith("-idp-applications"):
            # the applications function, asked to delete an account: everybody here
            # is an administrator by the provider's group, which it never deletes
            refusal = {"errorType": "ValueError", "errorMessage": (
                "this account is not deleted here: it is in a group an approval cannot give "
                "(launchpad-admins). Only the administration function deletes it")}
            return {"FunctionError": "Unhandled",
                    "Payload": io.BytesIO(json.dumps(refusal).encode())}
        email = json.loads(kwargs["Payload"])["email"]
        self.asked.append(email)
        if self.fail is not None:
            raise self.fail
        answer = {"email": email, "exists": True, "enabled": True, "emailVerified": True}
        if email in self.subject:
            answer["id"] = self.subject[email]
        groups = self.groups.get(email, [])
        if groups is not None:
            answer["groupPaths"] = groups
            answer["groups"] = [path.rsplit("/", 1)[-1] for path in groups if isinstance(path, str)]
        return {"Payload": io.BytesIO(json.dumps(answer).encode())}


@pytest.fixture
def provider(monkeypatch) -> oidc_fakes.FakeProvider:
    yield oidc_fakes.FakeProvider().install(monkeypatch)
    oidc.reset_cache()


@pytest.fixture
def directory(monkeypatch) -> Directory:
    fake = Directory()
    monkeypatch.setattr(identity_provider, "_lambda_client", lambda: fake)
    return fake


@pytest.fixture
def app(monkeypatch, provider, directory):
    monkeypatch.setenv("LAUNCHPAD_AUTH_USERNAME", ADMIN["username"])
    monkeypatch.setenv("LAUNCHPAD_AUTH_PASSWORD", ADMIN["password"])
    monkeypatch.setenv("LAUNCHPAD_PUBLIC_BASE_URL", CONSOLE)
    monkeypatch.setenv("LAUNCHPAD_OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("LAUNCHPAD_OIDC_CLIENT_SECRET", CLIENT_SECRET)
    monkeypatch.setenv("LAUNCHPAD_OIDC_DIRECTORY_FUNCTION", FUNCTION)
    get_settings.cache_clear()
    identity_provider.reset()
    yield create_app()
    get_settings.cache_clear()
    identity_provider.reset()


def _client(app) -> TestClient:
    return TestClient(app, base_url=CONSOLE, follow_redirects=False)


@pytest.fixture
def browser(app):
    with _client(app) as client:
        yield client


@pytest.fixture
def local_admin(app):
    with _client(app) as client:
        assert client.post("/api/auth/login", json=ADMIN).status_code == 200
        yield client


def _sso(client, provider, **claims):
    start = client.get("/api/auth/oidc/login")
    return client.get("/api/auth/oidc/callback",
                      params=provider.authorize(start.headers["location"], **claims))


def _row(sub: str) -> User | None:
    db = SessionLocal()
    try:
        row = db.query(User).filter(User.idp_subject == sub).one_or_none()
        if row is not None:
            db.expunge(row)
        return row
    finally:
        db.close()


def _status(client) -> dict:
    return client.get("/api/auth/status").json()


def _check(sub: str, directory: Directory) -> None:
    """One directory check for the account, as the periodic pass and the logout notice do."""
    db = SessionLocal()
    try:
        idp_directory.reconcile(db, db.query(User).filter(User.idp_subject == sub).one(),
                                get_settings(), client=directory)
    finally:
        db.close()


def _approved_member(browser, provider, local_admin, claims=ADA) -> User:
    assert "auth.account_pending" in _sso(browser, provider, **claims).headers["location"]
    patched = local_admin.patch(f"/api/users/{_row(claims['sub']).id}",
                                json={"status": "active", "workspace_ids": [DEFAULT_WORKSPACE_ID]})
    assert patched.status_code == 200, patched.text
    assert _sso(browser, provider, **claims).headers["location"] == "/"
    return _row(claims["sub"])


# ─── in the group ───────────────────────────────────────────────────────────────


def test_a_member_of_the_group_administers_the_console_from_the_first_sign_in(browser, provider):
    response = _sso(browser, provider, **BOSS, group_paths=["Admin", GROUP])

    assert response.status_code == 302 and response.headers["location"] == "/"
    me = _status(browser)
    assert (me["authenticated"], me["username"], me["role"]) == (True, "boss", "admin")
    row = _row("sub-boss")
    assert (row.role, row.role_source, row.status, row.expires_at) == (
        "admin", "idp_group", "active", None)
    # and administers: the admin-only list answers
    assert browser.get("/api/users").status_code == 200


@pytest.mark.parametrize("paths", [
    None, [], ["/Admin"], ["/launchpad-users"], ["/LAUNCHPAD-ADMINS"], ["/launchpad-admins2"],
    "/launchpad-admins", [["/launchpad-admins"]], [{"name": "/launchpad-admins"}],
    {"/launchpad-admins": True},
    # the group's bare name is not its path
    ["launchpad-admins"],
    # a group of the same name nested under another group is another group
    ["/launchpad-users/launchpad-admins"], ["/launchpad-admins/launchpad-admins"],
    ["/launchpad-users", "/x/launchpad-admins/"],
])
def test_anybody_else_waits_for_approval(browser, provider, paths):
    claims = {**ADA} if paths is None else {**ADA, "group_paths": paths}
    response = _sso(browser, provider, **claims)
    assert "auth_error=auth.account_pending" in response.headers["location"]
    row = _row("sub-ada")
    assert (row.role, row.role_source, row.status) == ("member", None, "pending")


def test_the_bare_names_coa_reads_make_nobody_a_console_administrator(browser, provider):
    """`groups` lists names, and a nested group has the same name as a top-level one: the
    console does not read that claim for this, whatever it lists."""
    response = _sso(browser, provider, **ADA, groups=["launchpad-admins"],
                    group_paths=["/launchpad-users/launchpad-admins"])
    assert "auth.account_pending" in response.headers["location"]
    assert _row("sub-ada").role == "member"


def test_a_nested_group_of_the_same_name_in_the_directory_makes_nobody_one(
        browser, provider, local_admin, directory):
    _approved_member(browser, provider, local_admin)
    directory.groups[ADA["email"]] = ["/launchpad-users/launchpad-admins"]

    _check("sub-ada", directory)

    assert (_row("sub-ada").role, _row("sub-ada").role_source) == ("member", None)


def test_coas_administrators_group_makes_nobody_a_console_administrator(browser, provider):
    """"Administrator of COA" and "administrator of the console" are two groups."""
    assert "auth.account_pending" in _sso(
        browser, provider, **ADA, group_paths=["Admin"]).headers["location"]


def test_a_member_put_in_the_group_is_an_administrator_at_the_next_sign_in_and_stops_expiring(
        browser, provider, local_admin):
    before = _approved_member(browser, provider, local_admin)
    assert before.role == "member" and before.expires_at is not None

    assert _sso(browser, provider, **ADA, group_paths=[GROUP]).headers["location"] == "/"

    row = _row("sub-ada")
    assert (row.role, row.role_source, row.expires_at) == ("admin", "idp_group", None)
    assert _status(browser)["role"] == "admin"


def test_an_account_the_console_disabled_stays_disabled_whatever_the_group_says(
        browser, provider, local_admin):
    assert _sso(browser, provider, **BOSS, group_paths=[GROUP]).headers["location"] == "/"
    row = _row("sub-boss")
    # the only administrator row: the last-administrator rule holds for a group administrator too
    refused = local_admin.patch(f"/api/users/{row.id}", json={"status": "disabled"})
    assert refused.status_code == 409 and refused.json()["code"] == "users.last_admin"
    with _client(browser.app) as second:
        other = {**ADA, "sub": "sub-two", "email": "two@acme-corp.com", "preferred_username": "two"}
        assert _sso(second, provider, **other, group_paths=[GROUP]).headers["location"] == "/"
    disabled = local_admin.patch(f"/api/users/{row.id}", json={"status": "disabled"})
    assert disabled.status_code == 200, disabled.text

    again = _sso(browser, provider, **BOSS, group_paths=[GROUP])

    assert "auth_error=auth.account_disabled" in again.headers["location"]
    assert _row("sub-boss").status == "disabled"
    assert _status(browser)["authenticated"] is False


def test_putting_a_disabled_member_in_the_group_does_not_enable_the_account(
        browser, provider, local_admin, directory):
    """The group decides the role; whether one account may be used at all stays the
    console's decision, at sign-in and at the directory check alike."""
    member = _approved_member(browser, provider, local_admin)
    assert local_admin.patch(
        f"/api/users/{member.id}", json={"status": "disabled"}).status_code == 200

    again = _sso(browser, provider, **ADA, group_paths=[GROUP])

    assert "auth_error=auth.account_disabled" in again.headers["location"]
    row = _row("sub-ada")
    assert (row.status, row.role, row.role_source) == ("disabled", "admin", "idp_group")
    assert _status(browser)["authenticated"] is False


def test_the_group_is_read_from_the_token_the_back_end_got_never_from_the_browser(
        browser, provider):
    """Whatever a browser adds to the callback, the role comes from the validated ID token."""
    start = browser.get("/api/auth/oidc/login")
    answer = provider.authorize(start.headers["location"], **ADA)
    response = browser.get(
        "/api/auth/oidc/callback",
        params={**answer, "groups": GROUP, "role": "admin"},
        headers={"X-Groups": GROUP, "X-Role": "admin"},
    )
    assert "auth.account_pending" in response.headers["location"]
    assert _row("sub-ada").role == "member"


# ─── out of the group ───────────────────────────────────────────────────────────


def test_taken_out_of_the_group_the_next_sign_in_is_a_members(browser, provider):
    assert _sso(browser, provider, **BOSS, group_paths=[GROUP]).headers["location"] == "/"
    with _client(browser.app) as other_device:
        assert _sso(other_device, provider, **BOSS, group_paths=[GROUP]).headers["location"] == "/"
        assert _status(other_device)["role"] == "admin"

        response = _sso(browser, provider, **BOSS, group_paths=[])

        assert response.headers["location"] == "/"
        me = _status(browser)
        assert (me["authenticated"], me["role"]) == (True, "member")
        # a business user: nothing that builds
        assert "agents.deploy" not in me["permissions"]
        assert browser.get("/api/users").status_code == 403
        row = _row("sub-boss")
        assert (row.role, row.role_source, row.status) == ("member", None, "active")
        # the validity starts at the demotion, for the default length
        left = users_service.as_utc(row.expires_at) - datetime.now(UTC)
        days = get_settings().auth_account_valid_days
        assert timedelta(days=days - 1) < left <= timedelta(days=days)
        # the session opened as an administrator on the other device is over
        assert _status(other_device)["authenticated"] is False


# ─── a token that lists no group, for an administrator the group made ────────────
#
# The bundled provider leaves the claim out for somebody in no group: "taken out of the
# group" and "the mapper is broken" look the same in a token. The directory is asked.


def _group_administrator(browser, provider, directory) -> None:
    directory.groups[BOSS["email"]] = [GROUP]
    assert _sso(browser, provider, **BOSS, group_paths=[GROUP]).headers["location"] == "/"
    assert _row("sub-boss").role_source == "idp_group"
    directory.asked.clear()


@pytest.mark.parametrize("claims", [{}, {"group_paths": []}, {"group_paths": ["/launchpad-users"]},
                                    {"groups": ["launchpad-admins"]}],
                         ids=["no-claim", "empty", "another-group", "names-only"])
def test_a_token_without_the_group_demotes_when_the_directory_agrees(
        browser, provider, directory, claims):
    """No claim at all is "in no group", not "nothing is known": it must demote."""
    _group_administrator(browser, provider, directory)
    assert provider_roles.membership_from_claims({**BOSS, **claims}, get_settings()) is False
    directory.groups[BOSS["email"]] = ["/launchpad-users"]
    with _client(browser.app) as other_device:
        directory.groups[BOSS["email"]] = [GROUP]
        assert _sso(other_device, provider, **BOSS, group_paths=[GROUP]).headers["location"] == "/"
        directory.groups[BOSS["email"]] = ["/launchpad-users"]
        directory.asked.clear()

        response = _sso(browser, provider, **BOSS, **claims)

        assert response.headers["location"] == "/"
        assert directory.asked == [BOSS["email"]]
        row = _row("sub-boss")
        assert (row.role, row.role_source, row.status) == ("member", None, "active")
        assert _status(browser)["role"] == "member"
        assert _status(other_device)["authenticated"] is False


def test_a_token_without_the_group_is_refused_when_the_directory_says_the_person_is_in_it(
        browser, provider, directory, caplog):
    """Token and directory disagree (a mapper somebody broke): nothing is changed, this
    sign-in is refused as a configuration error, and it is logged."""
    _group_administrator(browser, provider, directory)
    with _client(browser.app) as other_device:
        assert _sso(other_device, provider, **BOSS, group_paths=[GROUP]).headers["location"] == "/"
        directory.asked.clear()

        with caplog.at_level("ERROR", logger="launchpad.oidc"):
            response = _sso(browser, provider, **BOSS)

        assert "auth_error=auth.oidc_misconfigured" in response.headers["location"]
        assert directory.asked == [BOSS["email"]]
        row = _row("sub-boss")
        assert (row.role, row.role_source, row.status, row.expires_at) == (
            "admin", "idp_group", "active", None)
        # the refused browser has no new session; the administrator's other session is untouched
        assert _status(other_device)["role"] == "admin"
        assert other_device.get("/api/users").status_code == 200
    assert any("directory says the account is in it" in r.getMessage() for r in caplog.records)
    assert "boss@acme-corp.com" not in caplog.text


@pytest.mark.parametrize("unreachable", ["fails", "says-nothing-about-groups", "another-account",
                                         "not-configured"])
def test_a_token_without_the_group_demotes_when_the_directory_cannot_confirm_the_role(
        browser, provider, directory, monkeypatch, unreachable):
    """Towards less privilege: the role stays only when something confirms it."""
    _group_administrator(browser, provider, directory)
    if unreachable == "fails":
        directory.fail = RuntimeError("AccessDeniedException")
    elif unreachable == "says-nothing-about-groups":
        directory.groups[BOSS["email"]] = None
    elif unreachable == "another-account":
        directory.subject[BOSS["email"]] = "somebody-else"
    else:
        monkeypatch.setenv("LAUNCHPAD_OIDC_DIRECTORY_FUNCTION", "")
        get_settings.cache_clear()

    response = _sso(browser, provider, **BOSS)

    assert response.headers["location"] == "/"
    row = _row("sub-boss")
    assert (row.role, row.role_source) == ("member", None)
    assert _status(browser)["role"] == "member"


def test_nobody_else_is_asked_about(browser, provider, local_admin, directory):
    """Somebody in no group, an administrator promoted by hand, a first sign-in: the token
    takes nothing away from them, so the directory is not asked and they sign in as before."""
    member = _approved_member(browser, provider, local_admin)
    assert local_admin.patch(f"/api/users/{member.id}", json={"role": "admin"}).status_code == 200
    directory.asked.clear()

    assert _sso(browser, provider, **ADA).headers["location"] == "/"
    assert "auth.account_pending" in _sso(
        browser, provider, sub="sub-new", email="new@acme-corp.com", preferred_username="new",
        sid="s-n").headers["location"]

    assert directory.asked == []
    assert (_row("sub-ada").role, _row("sub-ada").role_source) == ("admin", None)


def test_a_token_that_lists_the_group_is_taken_at_its_word(browser, provider, directory):
    """The directory is asked before a role is taken away, never before one is given."""
    directory.groups[BOSS["email"]] = []
    assert _sso(browser, provider, **BOSS, group_paths=[GROUP]).headers["location"] == "/"
    assert directory.asked == []
    assert _row("sub-boss").role == "admin"


def test_taken_out_of_the_group_the_directory_check_demotes_without_waiting_for_a_sign_in(
        browser, provider, directory):
    assert _sso(browser, provider, **BOSS, group_paths=[GROUP]).headers["location"] == "/"
    held = console_credential(browser, provider, claims={**BOSS, "group_paths": [GROUP]})
    assert me(browser, held["token"]).status_code == 200

    directory.groups[BOSS["email"]] = [GROUP]
    _check("sub-boss", directory)
    assert _row("sub-boss").role == "admin" and _status(browser)["role"] == "admin"

    directory.groups[BOSS["email"]] = ["/launchpad-users"]
    _check("sub-boss", directory)

    row = _row("sub-boss")
    assert (row.role, row.role_source, row.status) == ("member", None, "active")
    # the administrator's session is over at once, not at its next request as an admin
    assert _status(browser)["authenticated"] is False
    # … and so is the `/v1` access credential the administrator confirmed
    assert credentials(row.id) == [] and me(browser, held["token"]).status_code == 401


# ── a `/v1` access credential is confirmed with a password: the same question ──


def _pairings() -> int:
    db = SessionLocal()
    try:
        return db.query(ApiPairing).filter(ApiPairing.status == "approved").count()
    finally:
        db.close()


def test_an_administrator_by_group_confirms_a_credential_and_stays_one(browser, provider,
                                                                       directory):
    assert _sso(browser, provider, **BOSS, group_paths=[GROUP]).headers["location"] == "/"
    held = console_credential(browser, provider, claims={**BOSS, "group_paths": [GROUP]})
    assert directory.asked == []  # a token that lists the group is taken at its word
    row = _row("sub-boss")
    assert (row.role, row.role_source) == ("admin", "idp_group")
    assert me(browser, held["token"]).status_code == 200


def test_a_confirmation_by_somebody_taken_out_of_the_group_issues_nothing_and_demotes(
        browser, provider, directory):
    """The console session is still an administrator's (the directory check has not come
    round yet); the password is entered for a credential, and the provider's answer no
    longer lists the group. As at a sign-in: the directory is asked, the account is a
    member again, every session ends — and no credential is made for the administrator
    the account was."""
    assert _sso(browser, provider, **BOSS, group_paths=[GROUP]).headers["location"] == "/"
    directory.groups[BOSS["email"]] = []
    asked = ask(browser)
    assert asked.status_code == 200, asked.text
    back = reauth(browser, provider, asked.json()["redirect"], BOSS)
    assert back.headers["location"].endswith("error=api_access.session_changed"), back.headers
    row = _row("sub-boss")
    assert (row.role, row.role_source, row.status) == ("member", None, "active")
    assert directory.asked == [BOSS["email"]]
    assert _status(browser)["authenticated"] is False
    assert credentials(row.id) == [] and _pairings() == 0
    assert browser.post("/api/auth/api-credentials/collect").status_code == 401


def test_a_confirmation_whose_token_and_directory_disagree_is_refused_and_changes_nothing(
        browser, provider, directory):
    assert _sso(browser, provider, **BOSS, group_paths=[GROUP]).headers["location"] == "/"
    directory.groups[BOSS["email"]] = [GROUP]
    asked = ask(browser)
    back = reauth(browser, provider, asked.json()["redirect"], BOSS)  # no group in the token
    assert back.headers["location"].endswith("error=auth.oidc_misconfigured"), back.headers
    row = _row("sub-boss")
    assert (row.role, row.role_source) == ("admin", "idp_group")
    assert _status(browser)["role"] == "admin"  # the session is left alone
    assert credentials(row.id) == [] and _pairings() == 0


def test_a_member_put_in_the_group_is_an_administrator_from_the_confirmation_on(
        browser, local_admin, provider, directory):
    _approved_member(browser, provider, local_admin)
    held = console_credential(browser, provider, claims={**ADA, "group_paths": [GROUP]})
    row = _row("sub-ada")
    assert (row.role, row.role_source, row.expires_at) == ("admin", "idp_group", None)
    assert me(browser, held["token"]).status_code == 200


def test_put_in_the_group_the_directory_check_promotes_a_signed_in_member(
        browser, provider, local_admin, directory):
    _approved_member(browser, provider, local_admin)
    directory.groups[ADA["email"]] = [GROUP]

    _check("sub-ada", directory)

    assert _row("sub-ada").role_source == "idp_group"
    # the role is read per request: the session that was a member's is an administrator's now
    assert _status(browser)["role"] == "admin"


@pytest.mark.parametrize("answer", [None])
def test_a_directory_that_does_not_report_groups_changes_nothing(
        browser, provider, directory, answer):
    assert _sso(browser, provider, **BOSS, group_paths=[GROUP]).headers["location"] == "/"
    directory.groups[BOSS["email"]] = answer
    _check("sub-boss", directory)
    assert _row("sub-boss").role == "admin"
    assert _status(browser)["authenticated"] is True


def test_an_administrator_promoted_by_hand_is_not_demoted_by_the_group(
        browser, provider, local_admin, directory):
    member = _approved_member(browser, provider, local_admin)
    assert local_admin.patch(f"/api/users/{member.id}", json={"role": "admin"}).status_code == 200

    assert _sso(browser, provider, **ADA, group_paths=[]).headers["location"] == "/"
    directory.groups[ADA["email"]] = []
    _check("sub-ada", directory)

    row = _row("sub-ada")
    assert (row.role, row.role_source) == ("admin", None)


def test_the_last_administrator_guard_does_not_keep_somebody_the_provider_withdrew(
        browser, provider, directory):
    """The only administrator row is a group administrator; the provider takes them out.
    The built-in administrator remains, so nobody is locked out."""
    assert _sso(browser, provider, **BOSS, group_paths=[GROUP]).headers["location"] == "/"
    directory.groups[BOSS["email"]] = []
    _check("sub-boss", directory)
    assert _row("sub-boss").role == "member"


# ─── the console does not overrule the provider ─────────────────────────────────


@pytest.mark.parametrize("patch", [
    {"role": "member"}, {"extend_days": 30}, {"expires_at": "2030-01-01T00:00:00Z"},
    {"expires_at": None}, {"role": "admin"},
])
def test_the_role_and_validity_of_a_group_administrator_cannot_be_changed_by_hand(
        browser, provider, local_admin, patch):
    assert _sso(browser, provider, **BOSS, group_paths=[GROUP]).headers["location"] == "/"
    row = _row("sub-boss")

    response = local_admin.patch(f"/api/users/{row.id}", json=patch)

    assert response.status_code == 409
    assert response.json()["code"] == "users.role_from_provider"
    after = _row("sub-boss")
    assert (after.role, after.role_source, after.expires_at) == ("admin", "idp_group", None)


def test_the_list_says_where_the_role_comes_from(browser, provider, local_admin):
    assert _sso(browser, provider, **BOSS, group_paths=[GROUP]).headers["location"] == "/"
    member = _approved_member(_client(browser.app), provider, local_admin)
    assert local_admin.patch(f"/api/users/{member.id}", json={"role": "admin"}).status_code == 200
    by_name = {item["username"]: item for item in local_admin.get("/api/users").json()["items"]}
    assert (by_name["boss"]["role"], by_name["boss"]["role_source"]) == ("admin", "idp_group")
    assert (by_name["ada"]["role"], by_name["ada"]["role_source"]) == ("admin", None)


def test_other_changes_to_a_group_administrator_are_the_consoles(browser, provider, local_admin):
    assert _sso(browser, provider, **BOSS, group_paths=[GROUP]).headers["location"] == "/"
    with _client(browser.app) as second:
        assert _sso(second, provider, **{**ADA, "sub": "sub-two", "email": "two@acme-corp.com",
                                         "preferred_username": "two"}, group_paths=[GROUP]
                    ).headers["location"] == "/"
    row = _row("sub-boss")
    # disabling one (another administrator remains) is a console decision
    assert local_admin.patch(f"/api/users/{row.id}", json={"status": "disabled"}).status_code == 200
    # Deleting is not: an account is deleted on both sides or not at all, and the provider
    # keeps an account that is in its administrators' group.
    refused = local_admin.delete(f"/api/users/{row.id}")
    assert refused.status_code == 409 and refused.json()["code"] == "users.identity_kept"
    assert "launchpad-admins" in refused.json()["detail"]["reason"]
    kept = _row("sub-boss")
    assert (kept.status, kept.role_source) == ("disabled", "idp_group")


# ─── another provider ───────────────────────────────────────────────────────────


def _reconfigured(monkeypatch, **env: str) -> TestClient:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    identity_provider.reset()
    return _client(create_app())


def test_another_provider_has_no_group_unless_the_deployment_names_one(monkeypatch, app, provider):
    with _reconfigured(monkeypatch, LAUNCHPAD_OIDC_PROVIDER="generic") as client:
        assert "auth.account_pending" in _sso(
            client, provider, **BOSS, groups=["launchpad-admins"],
            group_paths=[GROUP]).headers["location"]
        assert provider_roles.membership_from_claims({"groups": [GROUP]}, get_settings()) is None


def test_another_providers_group_and_claim_are_the_deployments_to_name(monkeypatch, app, provider):
    with _reconfigured(monkeypatch, LAUNCHPAD_OIDC_PROVIDER="generic",
                       LAUNCHPAD_OIDC_ADMIN_GROUP="console-owners",
                       LAUNCHPAD_OIDC_GROUPS_CLAIM="roles") as client:
        # the bundled provider's names mean nothing here
        assert "auth.account_pending" in _sso(
            client, provider, **ADA, groups=["launchpad-admins"],
            group_paths=[GROUP]).headers["location"]
        assert _sso(client, provider, **BOSS, roles=["console-owners"]).headers["location"] == "/"
        assert _status(client)["role"] == "admin"


def test_once_no_group_decides_any_more_a_group_administrator_can_be_demoted_by_hand(
        monkeypatch, app, provider):
    """Another provider, whose deployment named a group and later withdrew it: the role the
    group gave would stay for good if the console still refused to touch it."""
    named = {"LAUNCHPAD_OIDC_PROVIDER": "generic", "LAUNCHPAD_OIDC_ADMIN_GROUP": "console-owners"}
    with _reconfigured(monkeypatch, **named) as client:
        assert _sso(client, provider, **BOSS, groups=["console-owners"]).headers["location"] == "/"
        assert _sso(client, provider, **{**ADA, "sub": "sub-two", "email": "two@acme-corp.com",
                                         "preferred_username": "two"},
                    groups=["console-owners"]).headers["location"] == "/"
    row = _row("sub-boss")
    assert (row.role, row.role_source) == ("admin", "idp_group")
    with _reconfigured(monkeypatch, LAUNCHPAD_OIDC_ADMIN_GROUP="console-owners") as client:
        assert client.post("/api/auth/login", json=ADMIN).status_code == 200
        # while the group decides, the console refuses
        refused = client.patch(f"/api/users/{row.id}", json={"role": "member"})
        assert refused.status_code == 409 and refused.json()["code"] == "users.role_from_provider"
    monkeypatch.delenv("LAUNCHPAD_OIDC_ADMIN_GROUP")
    with _reconfigured(monkeypatch) as client:
        assert client.post("/api/auth/login", json=ADMIN).status_code == 200
        changed = client.patch(f"/api/users/{row.id}", json={"role": "member"})
        assert changed.status_code == 200, changed.text
    after = _row("sub-boss")
    assert (after.role, after.role_source) == ("member", None)


def test_the_bundled_providers_group_can_be_renamed_by_the_deployment(monkeypatch, app, provider):
    with _reconfigured(monkeypatch, LAUNCHPAD_OIDC_ADMIN_GROUP="console-owners") as client:
        assert "auth.account_pending" in _sso(
            client, provider, **ADA, group_paths=[GROUP]).headers["location"]
        assert "auth.account_pending" in _sso(
            client, provider, **ADA, group_paths=["console-owners"]).headers["location"]
        assert _sso(
            client, provider, **BOSS, group_paths=["/console-owners"]).headers["location"] == "/"


# ── a credential is renewed: the provider restates the person's groups ──────────
#
# A console session lasts eight hours and
# its next sign-in asks the provider; a credential lives for days without one. Every trade
# of its refresh token (the periodic keep-alive, and a `/v1` turn that needs the person's
# token) is answered with an ID token that lists the person's groups of that moment.


def _administrator_with_a_credential(browser, provider) -> tuple[User, dict]:
    assert _sso(browser, provider, **BOSS, group_paths=[GROUP]).headers["location"] == "/"
    held = console_credential(browser, provider, claims={**BOSS, "group_paths": [GROUP]})
    return _row("sub-boss"), held


def _due(user_id: str) -> None:
    """The credentials' last trade was three hours ago: the keep-alive pass takes them."""
    db = SessionLocal()
    try:
        for row in db.query(ApiCredential).filter(ApiCredential.user_id == user_id):
            row.refreshed_at = datetime.now(UTC) - timedelta(hours=3)
        db.commit()
    finally:
        db.close()


def _kept(user_id: str) -> list[str | None]:
    return [coa_delegation.unseal(row.refresh_token, get_settings())
            for row in credentials(user_id)]


def _confirmed(sub: str, *, hours_ago: float | None = None) -> datetime | None:
    """When the provider last said the account is in the group — or set it back."""
    db = SessionLocal()
    try:
        row = db.query(User).filter(User.idp_subject == sub).one()
        if hours_ago is not None:
            row.role_confirmed_at = datetime.now(UTC) - timedelta(hours=hours_ago)
            db.commit()
        return users_service.as_utc(row.role_confirmed_at)
    finally:
        db.close()


def test_a_renewal_that_lists_the_group_keeps_the_administrator_and_is_the_providers_word(
        browser, provider, directory):
    boss, held = _administrator_with_a_credential(browser, provider)
    (before,) = _kept(boss.id)
    earlier = _confirmed("sub-boss", hours_ago=5)
    _due(boss.id)
    assert api_access.keep_alive(get_settings()) == 1
    assert directory.asked == []  # a token that lists the group is taken at its word
    (after,) = _kept(boss.id)
    assert after != before and me(browser, held["token"]).status_code == 200
    row = _row("sub-boss")
    assert (row.role, row.role_source) == ("admin", "idp_group")
    assert _confirmed("sub-boss") > earlier


@pytest.mark.parametrize("directory_says", ["not in the group", "cannot be asked"])
def test_a_renewal_without_the_group_demotes_and_ends_the_credentials(
        browser, provider, directory, directory_says):
    """Taken out of the group at the provider; no sign-in follows, the credential goes on
    being used. The keep-alive's answer no longer lists the group: the directory is asked
    as at a sign-in, and when it agrees — or cannot be asked — the account is a member
    again and its sessions and credentials are over."""
    boss, held = _administrator_with_a_credential(browser, provider)
    other = console_credential(browser, provider, claims={**BOSS, "group_paths": [GROUP]},
                               name="second")
    provider.groups_now["sub-boss"] = []
    if directory_says == "cannot be asked":
        directory.fail = RuntimeError("the function cannot be invoked")
    else:
        directory.groups[BOSS["email"]] = []
    _due(boss.id)
    assert api_access.keep_alive(get_settings()) == 0
    row = _row("sub-boss")
    assert (row.role, row.role_source, row.status) == ("member", None, "active")
    assert directory.asked == [BOSS["email"]]  # once: the second credential is gone by then
    assert credentials(row.id) == []
    assert me(browser, held["token"]).status_code == 401
    assert me(browser, other["token"]).status_code == 401
    assert _status(browser)["authenticated"] is False


def test_a_renewal_whose_token_and_directory_disagree_changes_nothing_and_does_not_count(
        browser, provider, directory, caplog):
    boss, held = _administrator_with_a_credential(browser, provider)
    (before,) = _kept(boss.id)
    provider.groups_now["sub-boss"] = []
    directory.groups[BOSS["email"]] = [GROUP]
    _due(boss.id)
    caplog.set_level("ERROR", logger="launchpad.api_access")
    assert api_access.keep_alive(get_settings()) == 0
    assert "was not renewed (auth.oidc_misconfigured)" in caplog.text
    row = _row("sub-boss")
    assert (row.role, row.role_source) == ("admin", "idp_group")
    assert _kept(boss.id) == [before]  # the token the provider returned was not kept
    assert _status(browser)["role"] == "admin"
    assert me(browser, held["token"]).status_code == 200  # still good, until its token lapses


def test_a_turn_that_trades_the_credentials_token_hears_the_group_too(browser, provider,
                                                                      directory):
    """A credential in constant use never comes due for the keep-alive pass: its own turns
    trade the token. The same word is heard there."""
    boss, held = _administrator_with_a_credential(browser, provider)
    assert coa_delegation.user_token(boss.id, get_settings(), credential=held["id"]) is not None
    provider.groups_now["sub-boss"] = []
    with pytest.raises(AppError) as refused:
        coa_delegation.user_token(boss.id, get_settings(), credential=held["id"])
    assert (refused.value.code, refused.value.status_code) == ("auth.sign_in_again", 401)
    row = _row("sub-boss")
    assert (row.role, row.role_source) == ("member", None)
    assert credentials(row.id) == [] and me(browser, held["token"]).status_code == 401
    # token and directory disagreeing refuses the turn and changes nothing
    boss, held = _administrator_with_a_credential(browser, provider)
    provider.groups_now["sub-boss"] = []
    directory.groups[BOSS["email"]] = [GROUP]
    with pytest.raises(AppError) as refused:
        coa_delegation.user_token(boss.id, get_settings(), credential=held["id"])
    assert refused.value.code == oidc.CODE_MISCONFIGURED
    assert _row("sub-boss").role == "admin" and len(credentials(boss.id)) == 1


def test_a_renewal_says_nothing_without_an_id_token_or_with_somebody_elses(
        browser, provider, directory, monkeypatch):
    boss, held = _administrator_with_a_credential(browser, provider)
    provider.groups_now["sub-boss"] = []
    earlier = _confirmed("sub-boss", hours_ago=1)
    provider.refresh_id_tokens = False
    _due(boss.id)
    assert api_access.keep_alive(get_settings()) == 1
    # an ID token for another person (nothing a provider should answer with): ignored
    provider.refresh_id_tokens = True
    answer = provider.token_post

    def somebody_else(settings, url, form):
        status, document = answer(settings, url, form)
        if isinstance(document, dict) and "id_token" in document:
            document["id_token"] = provider.id_token(sub="sub-ada")
        return status, document

    monkeypatch.setattr(oidc, "_token_post", somebody_else)
    _due(boss.id)
    assert api_access.keep_alive(get_settings()) == 1
    row = _row("sub-boss")
    assert (row.role, row.role_source) == ("admin", "idp_group") and directory.asked == []
    assert _confirmed("sub-boss") == earlier  # … and it is not the provider's word either
    assert me(browser, held["token"]).status_code == 200


def test_a_member_put_in_the_group_is_an_administrator_from_the_renewal_on(
        browser, local_admin, provider, directory):
    ada = _approved_member(browser, provider, local_admin)
    held = console_credential(browser, provider, claims=ADA)
    provider.groups_now["sub-ada"] = [GROUP]
    _due(ada.id)
    assert api_access.keep_alive(get_settings()) == 1
    row = _row("sub-ada")
    assert (row.role, row.role_source, row.expires_at) == ("admin", "idp_group", None)
    assert me(browser, held["token"]).status_code == 200


# ── … and when the provider says nothing at all ─────────────────────────────────


def test_an_administrator_by_group_nobody_confirmed_for_a_session_has_no_credential(
        browser, provider, directory):
    """Neither a renewal nor the directory has said "in the group" for longer than a
    console session lasts (eight hours): the credential is over — the account is not
    demoted, nothing says it left the group; the person pairs again and that confirmation
    asks the provider."""
    boss, held = _administrator_with_a_credential(browser, provider)
    limit = get_settings().auth_session_ttl_seconds / 3600
    _confirmed("sub-boss", hours_ago=limit - 0.1)
    assert me(browser, held["token"]).status_code == 200
    _confirmed("sub-boss", hours_ago=limit + 0.1)
    assert me(browser, held["token"]).status_code == 401
    assert credentials(boss.id) == []
    row = _row("sub-boss")
    assert (row.role, row.role_source) == ("admin", "idp_group")
    assert _status(browser)["role"] == "admin"  # the console session has its own eight hours
    # pairing again is all it takes: the confirmation's token lists the group
    again = console_credential(browser, provider, claims={**BOSS, "group_paths": [GROUP]})
    assert me(browser, again["token"]).status_code == 200


def test_the_directory_and_a_sign_in_are_the_providers_word_as_well(browser, provider,
                                                                    directory):
    boss, held = _administrator_with_a_credential(browser, provider)
    _confirmed("sub-boss", hours_ago=7.9)
    directory.groups[BOSS["email"]] = [GROUP]
    _check("sub-boss", directory)  # the periodic directory check
    assert datetime.now(UTC) - _confirmed("sub-boss") < timedelta(minutes=1)
    _confirmed("sub-boss", hours_ago=7.9)
    assert _sso(browser, provider, **BOSS, group_paths=[GROUP]).headers["location"] == "/"
    assert datetime.now(UTC) - _confirmed("sub-boss") < timedelta(minutes=1)
    assert me(browser, held["token"]).status_code == 200


def test_the_limit_is_only_for_administrators_the_group_made(browser, local_admin, provider,
                                                             directory):
    ada = _approved_member(browser, provider, local_admin)
    patched = local_admin.patch(f"/api/users/{ada.id}", json={"role": "admin"})
    assert patched.status_code == 200, patched.text
    held = console_credential(browser, provider, claims=ADA)
    row = _row("sub-ada")
    assert (row.role, row.role_source, row.role_confirmed_at) == ("admin", None, None)
    assert me(browser, held["token"]).status_code == 200
    assert provider_roles.unconfirmed(row, datetime.now(UTC) + timedelta(days=5)) is False
    # an administrator the group made whose confirmation was never recorded has not been
    # confirmed
    row.role_source = users_service.ROLE_SOURCE_GROUP
    assert provider_roles.unconfirmed(row, datetime.now(UTC)) is True
