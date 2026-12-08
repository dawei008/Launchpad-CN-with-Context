"""Applying for an account and deciding the applications.

The console keeps no applications: they are accounts at the identity provider that may not
sign in yet, listed and decided through the provider's applications function. Here that
function is a stand-in with the real one's contract (`coa/idp/init/applications.py`): it
acts on a waiting account only and refuses with a `ValueError` otherwise. The real function
against a real provider is walked in `tests/e2e/oidc-local/applications.py`.

Contract: `docs/cn/interfaces/users-and-ownership.md` §9.7.
"""

from __future__ import annotations

import io
import json
import threading
import time
import urllib.parse
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.main import create_app
from app.models.ledger import User
from app.services import identity_provider, idp_applications, oidc
from tests import accounts, oidc_fakes
from tests.oidc_fakes import CLIENT_SECRET, CONSOLE, ISSUER

ADMIN = {"username": "operator", "password": "s3cret-pass"}
FUNCTION = "coa3-v3-idp-applications"
ZHANG = "5f0c0f6e-1111-4222-8333-000000000001"
LI = "5f0c0f6e-1111-4222-8333-000000000002"


class Applications:
    """The identity stack's applications function, as the host invokes it."""

    def __init__(self) -> None:
        self.waiting: dict[str, dict[str, Any]] = {}
        # what the provider reports apart: accounts that cannot sign in and are not applications
        self.unclassified: list[Any] = []
        self.approved: dict[str, dict[str, Any]] = {}
        self.asked: list[dict[str, Any]] = []
        self.function_names: list[str] = []
        self.fail: Exception | None = None
        self.answer: Any = None  # answer every request with this instead
        self.approval_answer: Any = None  # answer an approval with this, changing nothing
        self.approval_extra: dict[str, Any] = {}  # more keys of an approval's answer
        self.groups = ["launchpad-users"]
        self.open = True
        # how many the provider counts apart, when it counts more than it names
        self.unclassified_total: int | None = None
        # applications a rejection keeps (it signed in before, …)
        self.kept: set[str] = set()
        # a function older than the console: one whole list, no batch
        self.older = False

    def apply(self, user_id: str, username: str, contact: str = "", *, problem: str | None = None,
              source: str | None = "203.0.113.9") -> None:
        self.waiting[user_id] = {
            "id": user_id,
            "username": username,
            "contactEmail": contact or f"{username}@corp.example",
            "email": None if "@" in username else f"{username}@platform.invalid",
            "appliedAt": "2026-12-01T08:00:00Z",
            "source": source,
            "problem": problem,
        }

    def invoke(self, FunctionName: str, InvocationType: str, Payload: bytes) -> dict[str, Any]:  # noqa: N803
        assert InvocationType == "RequestResponse"
        self.function_names.append(FunctionName)
        if self.fail is not None:
            raise self.fail
        event = json.loads(Payload)
        self.asked.append(event)
        if self.answer is not None:
            return {"Payload": io.BytesIO(json.dumps(self.answer).encode())}
        try:
            return {"Payload": io.BytesIO(json.dumps(self._act(event)).encode())}
        except ValueError as refusal:
            body = {"errorMessage": str(refusal), "errorType": "ValueError"}
            return {"FunctionError": "Unhandled", "Payload": io.BytesIO(json.dumps(body).encode())}

    def _act(self, event: dict[str, Any]) -> dict[str, Any]:
        action = event["action"]
        registration = {"open": self.open, "reason": None}
        if self.older:
            self._as_an_older_function(event)
        if action == "list-applications" and "id" in event:
            assert set(event) == {"action", "id"}
            found = self.waiting.get(event["id"])
            return {"applications": [found] if found else [], "groups": self.groups,
                    "registration": registration}
        if action == "list-applications":
            return {**self._page(event), "registration": registration}
        if action == "reject-applications":
            return {**self._reject_several(event), "registration": registration}
        waiting = self.waiting.get(event["id"])
        if waiting is None:
            if event["id"] in self.approved:
                raise ValueError("this account is not an application: it was approved")
            return {"id": event["id"], "username": event["username"], "found": False,
                    "approved": False, "rejected": False}
        if waiting["username"] != event["username"]:
            raise ValueError("the id and the login name do not belong to the same account")
        if action == "approve-application":
            assert set(event) <= {"action", "id", "username", "groups", "by", "grants"}
            # what the console says on the two actions that take the data service's grants back
            assert event["grants"] == "revoke"
            if set(event.get("groups") or []) - set(self.groups):
                raise ValueError("an approval may add launchpad-users; not Admin")
            if self.approval_answer is not None:
                return self.approval_answer
            self.approved[event["id"]] = self.waiting.pop(event["id"])
            return {"id": event["id"], "username": waiting["username"], "email": waiting["email"],
                    "groups": event.get("groups") or [], "found": True, "approved": True,
                    "by": event.get("by"), "registration": registration, **self.approval_extra}
        assert action == "reject-application" and set(event) <= {"action", "id", "username", "by"}
        del self.waiting[event["id"]]
        return {"id": event["id"], "username": waiting["username"], "found": True,
                "rejected": True, "by": event.get("by"), "registration": registration}

    def _as_an_older_function(self, event: dict[str, Any]) -> None:
        """Refuse a page and a batch the way a function that reads the whole list does."""
        asked = sorted(set(event) - {"action"})
        if event["action"] == "list-applications" and asked:
            raise ValueError(f"list-applications does not take {', '.join(asked)}")
        if event["action"] == "reject-applications":
            raise ValueError(
                "this function answers list-, approve-, reject- and check-applications and "
                "delete-approved-account only; every other action is the administration "
                "function's"
            )

    def _page(self, event: dict[str, Any]) -> dict[str, Any]:
        assert set(event) <= {"action", "first", "max", "search"}
        search = event.get("search", "")
        kept = sorted(
            (a for a in self.waiting.values() if search in a["username"]),
            key=lambda a: a["username"],
        )
        first, size = event.get("first", 0), event.get("max", 50)
        counted = self.unclassified_total
        return {
            "applications": kept[first:first + size],
            "total": len(kept),
            "groups": self.groups,
            "unclassified": self.unclassified,
            "unclassifiedTotal": len(self.unclassified) if counted is None else counted,
        }

    def _reject_several(self, event: dict[str, Any]) -> dict[str, Any]:
        assert set(event) == {"action", "applications", "by"}
        answer: dict[str, Any] = {"rejected": [], "notFound": [], "refused": [], "by": event["by"]}
        for named in event["applications"]:
            if named["id"] in self.kept:
                why = "this account is not deleted here: it has signed in before"
                answer["refused"].append({**named, "why": why})
            elif named["id"] not in self.waiting:
                answer["notFound"].append(named)
            else:
                del self.waiting[named["id"]]
                answer["rejected"].append(named)
        return answer

    def actions(self) -> list[str]:
        return [event["action"] for event in self.asked]


@pytest.fixture
def provider(monkeypatch) -> oidc_fakes.FakeProvider:
    yield oidc_fakes.FakeProvider().install(monkeypatch)
    oidc.reset_cache()


@pytest.fixture
def function(monkeypatch) -> Applications:
    fake = Applications()
    monkeypatch.setattr(identity_provider, "_lambda_client", lambda: fake)
    return fake


@pytest.fixture
def app(monkeypatch, provider, function):
    monkeypatch.setenv("LAUNCHPAD_AUTH_USERNAME", ADMIN["username"])
    monkeypatch.setenv("LAUNCHPAD_AUTH_PASSWORD", ADMIN["password"])
    monkeypatch.setenv("LAUNCHPAD_PUBLIC_BASE_URL", CONSOLE)
    monkeypatch.setenv("LAUNCHPAD_OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("LAUNCHPAD_OIDC_CLIENT_SECRET", CLIENT_SECRET)
    monkeypatch.setenv("LAUNCHPAD_OIDC_APPLICATIONS_FUNCTION", FUNCTION)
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
def admin(app):
    with _client(app) as client:
        assert client.post("/api/auth/login", json=ADMIN).status_code == 200
        yield client


def _user(sub: str) -> User | None:
    db = SessionLocal()
    try:
        row = db.query(User).filter(User.idp_subject == sub).one_or_none()
        if row is not None:
            db.expunge(row)
        return row
    finally:
        db.close()


def _sso(client, provider, **claims):
    start = client.get("/api/auth/oidc/login")
    return client.get("/api/auth/oidc/callback",
                      params=provider.authorize(start.headers["location"], **claims))


def _reconfigured(monkeypatch, **env: str) -> TestClient:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    identity_provider.reset()
    return _client(create_app())


# ─── somebody without an account ────────────────────────────────────────────────


def test_the_sign_in_page_is_told_where_somebody_without_an_account_goes(browser):
    status = browser.get("/api/auth/status").json()
    assert status["apply_url"] == "/api/auth/oidc/apply"
    assert status["authenticated"] is False


def test_applying_is_a_sign_in_request_that_asks_for_the_providers_registration_page(
        browser, provider, function):
    response = browser.get("/api/auth/oidc/apply")

    assert response.status_code == 302
    assert response.headers["cache-control"] == "no-store"
    location = urllib.parse.urlsplit(response.headers["location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == (
        provider.discovery()["authorization_endpoint"])
    query = dict(urllib.parse.parse_qsl(location.query))
    # "Initiating User Registration via OpenID Connect": the provider shows its own page
    assert query["prompt"] == "create"
    # … and everything else is the sign-in request, PKCE and all: the provider refuses a
    # request of this client without it
    sign_in = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(
        browser.get("/api/auth/oidc/login").headers["location"]).query))
    assert set(query) == set(sign_in) | {"prompt"}
    for same in ("client_id", "redirect_uri", "response_type", "scope", "code_challenge_method"):
        assert query[same] == sign_in[same]
    assert query["state"] != sign_in["state"] and len(query["code_challenge"]) >= 43
    # nothing about the applicant passes through this backend, and nothing is asked of
    # the applications function for somebody who has not been approved
    assert function.asked == []


def test_what_is_added_to_the_sign_in_request_cannot_replace_a_parameter_of_its_own(
        browser, provider, monkeypatch):
    """The registration request is the sign-in request plus `prompt`. Were an addition able
    to replace `client_id`, `redirect_uri`, `state` or the PKCE challenge, the code of the
    person's next sign-in could be sent somewhere else, or bound to nothing."""
    hostile = {
        "prompt": "create", "client_id": "somebody-else", "response_type": "token",
        "redirect_uri": "https://elsewhere.example/cb", "scope": "openid offline_access",
        "state": "fixed", "nonce": "fixed", "code_challenge": "x" * 43,
        "code_challenge_method": "plain", "max_age": "999999",
    }
    monkeypatch.setattr(identity_provider.KeycloakProvider, "registration_request",
                        lambda self, settings: dict(hostile))

    query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(
        browser.get("/api/auth/oidc/apply").headers["location"]).query))
    sign_in = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(
        browser.get("/api/auth/oidc/login").headers["location"]).query))

    assert query["prompt"] == "create"
    for own in ("client_id", "redirect_uri", "response_type", "scope", "code_challenge_method",
                "max_age"):
        assert query[own] == sign_in[own], own
    for fresh in ("state", "nonce", "code_challenge"):
        assert query[fresh] != hostile[fresh], fresh


def test_applying_needs_no_session_and_creates_nothing_here(browser):
    assert browser.get("/api/auth/oidc/apply").status_code == 302
    assert browser.get("/api/auth/status").json()["authenticated"] is False
    db = SessionLocal()
    try:
        assert db.query(User).count() == 0
    finally:
        db.close()


def test_an_answer_with_a_code_is_an_ordinary_first_sign_in(browser, provider):
    """Not what the bundled provider does for an application (it issues no code), but if
    a provider ever lets a new registrant through, the callback treats it as the first
    sign-in it then is: a pending account, no session."""
    start = browser.get("/api/auth/oidc/apply")
    answer = provider.authorize(start.headers["location"], sub="sub-new", email="new@corp.example",
                                preferred_username="new", sid="sid-n")
    response = browser.get("/api/auth/oidc/callback", params=answer)
    assert "auth_error=auth.account_pending" in response.headers["location"]
    assert _user("sub-new").status == "pending"
    assert browser.get("/api/auth/status").json()["authenticated"] is False


def test_the_function_is_the_one_next_to_the_read_only_function_unless_another_is_named(
        monkeypatch, app, function):
    """A running host knows the read-only function's name and learns no new one: the
    applications function is the same stack's, and the host's role may invoke that one."""
    with _reconfigured(monkeypatch, LAUNCHPAD_OIDC_APPLICATIONS_FUNCTION="",
                       LAUNCHPAD_OIDC_DIRECTORY_FUNCTION="coa3-v3-idp-directory") as client:
        assert client.get("/api/auth/status").json()["apply_url"] == "/api/auth/oidc/apply"
        assert client.post("/api/auth/login", json=ADMIN).status_code == 200
        assert client.get("/api/users/applications").status_code == 200
    assert function.function_names == ["coa3-v3-idp-applications"]


def test_a_directory_function_of_another_shape_names_no_applications_function(
        monkeypatch, app, function):
    with _reconfigured(monkeypatch, LAUNCHPAD_OIDC_APPLICATIONS_FUNCTION="",
                       LAUNCHPAD_OIDC_DIRECTORY_FUNCTION="somebody-elses-lookup") as client:
        assert client.get("/api/auth/status").json()["apply_url"] is None
        assert client.get("/api/auth/oidc/apply").status_code == 404
    assert function.asked == []


def test_the_offer_follows_what_the_provider_last_said_and_asks_nobody(browser, provider, function):
    """The bundled provider lists `prompt=create` only while its registration page is open
    (an operator closes it, and so does a realm whose gate is not intact)."""
    calls = len(provider.calls)
    # nothing heard from the provider yet: the offer stands, and status asked nobody
    assert browser.get("/api/auth/status").json()["apply_url"] == "/api/auth/oidc/apply"
    assert len(provider.calls) == calls
    # a sign-in starts: now the provider's word is known
    provider.discovery_overrides = {"prompt_values_supported": ["none", "login", "consent"]}
    assert browser.get("/api/auth/oidc/login").status_code == 302
    seen = len(provider.calls)
    assert browser.get("/api/auth/status").json()["apply_url"] is None
    assert len(provider.calls) == seen and function.asked == []
    # the route itself still leads to the provider, whose page says that it is closed
    assert browser.get("/api/auth/oidc/apply").status_code == 302


@pytest.mark.parametrize("env", [
    {"LAUNCHPAD_OIDC_APPLICATIONS_FUNCTION": ""},
    # another provider: registering there is that provider's business, on its own pages
    {"LAUNCHPAD_OIDC_PROVIDER": "generic"},
])
def test_without_applications_the_console_offers_none(monkeypatch, app, function, env):
    with _reconfigured(monkeypatch, **env) as client:
        assert client.get("/api/auth/status").json()["apply_url"] is None
        refused = client.get("/api/auth/oidc/apply")
        assert refused.status_code == 404
        assert refused.json()["code"] == "applications.not_supported"
        assert client.post("/api/auth/login", json=ADMIN).status_code == 200
        for response in (
            client.get("/api/users/applications"),
            client.post(f"/api/users/applications/{ZHANG}/approve", json={}),
            client.post(f"/api/users/applications/{ZHANG}/reject"),
        ):
            assert response.status_code == 404
            assert response.json()["code"] == "applications.not_supported"
    assert function.asked == []


def test_without_unified_sign_in_the_route_does_not_exist(monkeypatch, app):
    with _reconfigured(monkeypatch, LAUNCHPAD_OIDC_ISSUER="") as client:
        assert client.get("/api/auth/status").json()["apply_url"] is None
        assert client.get("/api/auth/oidc/apply").status_code == 404


# ─── the administrator's list ───────────────────────────────────────────────────


def test_accounts_the_provider_reports_apart_are_named_and_are_not_applications(admin, function):
    """An account that cannot sign in and is not an application (its mark went missing, an
    approval stopped half-way) is an operator's to look at: the list names it, by login name
    only, and it is not among the applications — so nothing here can approve or reject it."""
    function.apply(ZHANG, "zhangsan")
    function.unclassified = [
        {"id": LI, "username": "lisi", "why": "it has an e-mail address, lisi@elsewhere.example"},
        {"id": "x", "username": "bad\u202ename"},
        {"username": 7},
        "nonsense",
    ] + [{"id": f"n{i}", "username": f"extra{i}"} for i in range(30)]
    # the provider counts some it cannot name (it would have to read every account)
    function.unclassified_total = 40

    body = admin.get("/api/users/applications").json()

    assert [item["username"] for item in body["items"]] == ["zhangsan"]
    assert body["unclassified"][:2] == ["lisi", "badname"]
    assert len(body["unclassified"]) == 20 and body["unclassified_total"] == 40
    assert "elsewhere.example" not in json.dumps(body)  # the reason stays with the operator
    for action in ("approve", "reject"):
        assert admin.post(f"/api/users/applications/{LI}/{action}", json={}).status_code == 404


def test_the_list_shows_who_applied_with_what_they_typed_when_and_from_where(admin, function):
    function.apply(ZHANG, "zhangsan", "zhang.san@corp.example")
    function.apply(LI, "lisi", source=None)

    body = admin.get("/api/users/applications").json()

    assert body["total"] == 2
    # by login name, the order the provider pages them in
    assert [item["username"] for item in body["items"]] == ["lisi", "zhangsan"]
    assert body["items"][1] == {
        "id": ZHANG,
        "username": "zhangsan",
        "contact_email": "zhang.san@corp.example",
        "applied_at": "2026-12-01T16:00:00+08:00",  # the console's display zone
        "source": "203.0.113.9",
        "approvable": True,
        "problem": None,
    }
    assert body["items"][0]["source"] is None
    assert body["groups"] == ["launchpad-users"]
    assert body["registration"] == {"open": True, "reason": None}
    assert (body["unclassified"], body["unclassified_total"]) == ([], 0)
    assert function.function_names == [FUNCTION]


def test_a_login_name_that_can_only_be_rejected_is_marked(admin, function):
    function.apply(ZHANG, "local-admin", problem="this login name is reserved")
    (item,) = admin.get("/api/users/applications").json()["items"]
    assert item["approvable"] is False
    assert item["problem"] == "this login name is reserved"


def test_what_an_applicant_typed_is_passed_on_as_bounded_text(admin, function):
    function.apply(ZHANG, "zhang‮san\n", "<img src=x onerror=alert(1)>" + "a" * 600)
    function.waiting[ZHANG]["source"] = {"not": "text"}
    (item,) = admin.get("/api/users/applications").json()["items"]
    assert item["username"] == "zhangsan"  # no control or direction-override character
    assert len(item["contact_email"]) == 254
    assert item["source"] is None


@pytest.mark.parametrize("answer", [
    [], "no", {"applications": "x"}, {"applications": [1, {"id": 7}]},
])
def test_an_answer_that_is_not_a_list_of_applications_shows_none(admin, function, answer):
    function.answer = answer
    response = admin.get("/api/users/applications")
    if isinstance(answer, dict):
        assert response.status_code == 200 and response.json()["items"] == []
    else:
        assert response.status_code == 503
        assert response.json()["code"] == "applications.unavailable"


def test_a_function_that_cannot_be_reached_is_said_so(admin, function):
    function.fail = RuntimeError("AccessDeniedException: not authorized")
    response = admin.get("/api/users/applications")
    assert response.status_code == 503
    assert response.json()["code"] == "applications.unavailable"
    # the AWS error is for the log, not for the page
    assert "AccessDenied" not in response.text


def test_only_an_administrator_sees_or_decides_applications(app, browser, function):
    function.apply(ZHANG, "zhangsan")
    with _client(app) as member:
        accounts.member(member, "ada")
        calls = (
            lambda c: c.get("/api/users/applications"),
            lambda c: c.post(f"/api/users/applications/{ZHANG}/approve", json={}),
            lambda c: c.post(f"/api/users/applications/{ZHANG}/reject"),
        )
        for call in calls:
            assert call(member).status_code == 403
            assert call(browser).status_code == 401
    assert function.asked == []
    assert ZHANG in function.waiting


# ─── approving ──────────────────────────────────────────────────────────────────


def test_approving_lets_the_applicant_in_at_the_provider_and_gives_them_their_console_account(
        admin, browser, provider, function):
    function.apply(ZHANG, "zhangsan", "zhang.san@corp.example")

    response = admin.post(f"/api/users/applications/{ZHANG}/approve", json={
        "groups": ["launchpad-users"], "workspace_ids": [DEFAULT_WORKSPACE_ID], "extend_days": 30,
    })

    assert response.status_code == 200, response.text
    account = response.json()
    assert account["username"] == "zhangsan"
    assert account["status"] == "active"
    # the provider's address for the account, never the one the applicant typed
    assert account["email"] == "zhangsan@platform.invalid"
    assert account["workspaces"] == [DEFAULT_WORKSPACE_ID]
    assert 29 <= account["days_remaining"] <= 30
    # a business user: nothing that creates or changes resources
    assert account["permissions"]["agents.deploy"] is False
    assert function.asked[-1] == {
        "action": "approve-application", "id": ZHANG, "username": "zhangsan",
        "groups": ["launchpad-users"], "by": ADMIN["username"], "grants": "revoke",
    }
    assert function.waiting == {}
    # one approval, not two: the person's first sign-in is a session
    signed_in = _sso(browser, provider, sub=ZHANG, email="zhangsan@platform.invalid",
                     preferred_username="zhangsan", sid="sid-z")
    assert signed_in.status_code == 302 and signed_in.headers["location"] == "/"
    me = browser.get("/api/auth/status").json()
    assert (me["authenticated"], me["username"], me["role"]) == (True, "zhangsan", "member")


@pytest.mark.parametrize("answer", [
    {"id": ZHANG, "username": "zhangsan", "found": True, "approved": False},
    {"id": ZHANG, "username": "zhangsan", "found": False, "approved": False},
    {"id": ZHANG, "username": "zhangsan", "email": "zhangsan@platform.invalid", "approved": "yes"},
    {"id": ZHANG, "username": "zhangsan", "email": "zhangsan@platform.invalid"},
    {"id": ZHANG, "username": "zhangsan", "approved": True},  # approved, but under no address
    {},
])
def test_only_the_providers_plain_yes_makes_a_console_account(admin, function, answer):
    """The console account is what lets the person in on their first sign-in without a
    second approval: it is made only when the provider says the application was approved."""
    function.apply(ZHANG, "zhangsan")
    function.approval_answer = answer

    response = admin.post(f"/api/users/applications/{ZHANG}/approve", json={})

    assert response.status_code == 404 and response.json()["code"] == "applications.not_found"
    assert _user(ZHANG) is None


def test_an_approval_without_choices_is_a_business_user_with_the_default_validity(admin, function):
    function.apply(ZHANG, "zhangsan")
    account = admin.post(f"/api/users/applications/{ZHANG}/approve", json={}).json()
    assert account["status"] == "active"
    assert account["workspaces"] == []
    valid_days = get_settings().auth_account_valid_days
    assert account["days_remaining"] in (valid_days - 1, valid_days)
    assert function.asked[-1]["groups"] == []


def test_the_permissions_an_administrator_names_are_granted(admin, function):
    function.apply(ZHANG, "zhangsan")
    account = admin.post(f"/api/users/applications/{ZHANG}/approve",
                         json={"permissions": {"agents.deploy": True}}).json()
    assert account["permissions"]["agents.deploy"] is True
    assert account["permissions"]["eval.run"] is False


def test_a_console_account_that_already_uses_the_address_stops_the_approval_before_the_provider(
        admin, function):
    """An earlier account of the same login name, deleted at the provider and never in
    the console: approving would let the applicant in at the provider and then refuse
    their first sign-in here."""
    accounts.first_sign_in("zhangsan", email="zhangsan@platform.invalid")
    function.apply(ZHANG, "zhangsan")

    response = admin.post(f"/api/users/applications/{ZHANG}/approve", json={})

    assert response.status_code == 409
    assert response.json()["code"] == "applications.console_conflict"
    assert function.actions() == ["list-applications"]  # nothing was decided
    assert ZHANG in function.waiting
    assert _user(ZHANG) is None


def test_what_the_provider_refuses_is_refused_here_with_its_reason_and_no_account_is_made(
        admin, function):
    function.apply(ZHANG, "zhangsan")
    response = admin.post(f"/api/users/applications/{ZHANG}/approve", json={"groups": ["Admin"]})
    assert response.status_code == 409
    error = response.json()
    assert error["code"] == "applications.refused" and "Admin" in error["message"]
    assert _user(ZHANG) is None
    assert ZHANG in function.waiting


def test_an_application_that_can_only_be_rejected_is_not_sent_for_approval(admin, function):
    function.apply(ZHANG, "local-admin", problem="this login name is reserved")
    response = admin.post(f"/api/users/applications/{ZHANG}/approve", json={})
    assert response.status_code == 409
    assert response.json()["code"] == "applications.refused"
    assert function.actions() == ["list-applications"]


def test_an_application_somebody_else_decided_meanwhile_is_gone(admin, function):
    response = admin.post(f"/api/users/applications/{ZHANG}/approve", json={})
    assert response.status_code == 404
    assert response.json()["code"] == "applications.not_found"


def test_the_function_failing_half_way_leaves_no_console_account(admin, function):
    function.apply(ZHANG, "zhangsan")
    calls = {"n": 0}
    original = function.invoke

    def failing(**kwargs):
        calls["n"] += 1
        if calls["n"] == 2:  # the list went through, the approval did not
            raise TimeoutError("read timeout")
        return original(**kwargs)

    function.invoke = failing
    response = admin.post(f"/api/users/applications/{ZHANG}/approve", json={})
    assert response.status_code == 503
    assert _user(ZHANG) is None


@pytest.mark.parametrize("body", [
    {"status": "active"}, {"role": "admin"}, {"groups": "launchpad-users"},
    {"extend_days": 0}, {"permissions": {"agents.deploy": "yes"}}, {"username": "other"},
])
def test_an_approval_takes_the_administrators_choices_and_nothing_else(admin, function, body):
    function.apply(ZHANG, "zhangsan")
    assert admin.post(f"/api/users/applications/{ZHANG}/approve", json=body).status_code == 422
    assert function.asked == []


@pytest.mark.parametrize("bad", ["..%2Fusers", "x" * 65, "a b", "abc'--"])
def test_an_id_that_is_not_one_asks_nobody(admin, function, bad):
    assert admin.post(f"/api/users/applications/{bad}/approve", json={}).status_code == 404
    assert admin.post(f"/api/users/applications/{bad}/reject").status_code == 404
    assert function.asked == []


# ─── rejecting ──────────────────────────────────────────────────────────────────


def test_rejecting_deletes_the_application_at_the_provider_and_leaves_nothing_here(admin, function):
    function.apply(ZHANG, "zhangsan")

    response = admin.post(f"/api/users/applications/{ZHANG}/reject")

    assert response.status_code == 200 and response.json() == {"ok": True, "rejected": True}
    assert function.asked[-1] == {
        "action": "reject-application", "id": ZHANG, "username": "zhangsan",
        "by": ADMIN["username"],
    }
    assert function.waiting == {} and _user(ZHANG) is None
    # the login name can be applied for again, and that is a new application
    function.apply(LI, "zhangsan")
    assert [item["id"] for item in admin.get("/api/users/applications").json()["items"]] == [LI]


def test_rejecting_what_is_gone_is_a_404(admin, function):
    assert admin.post(f"/api/users/applications/{ZHANG}/reject").status_code == 404


def test_an_approved_account_cannot_be_rejected_through_here(admin, function):
    function.apply(ZHANG, "zhangsan")
    assert admin.post(f"/api/users/applications/{ZHANG}/approve", json={}).status_code == 200
    # it is not in the list any more, so there is nothing to name
    assert admin.post(f"/api/users/applications/{ZHANG}/reject").status_code == 404
    assert _user(ZHANG).status == "active"
    assert "reject-application" not in function.actions()


# ─── many at once: a page, a count, several rejected in one call ─────────────────


def _many(function, count: int) -> list[str]:
    ids = [f"5f0c0f6e-1111-4222-8333-{i:012d}" for i in range(100, 100 + count)]
    for number, application_id in enumerate(ids):
        function.apply(application_id, f"applicant{number:04d}")
    return ids


def test_the_list_is_one_page_with_how_many_wait_in_all(admin, function):
    """However many wait, one request asks the provider for one page: what the Users page
    reads, and how long it takes, does not grow with them."""
    _many(function, 130)

    first = admin.get("/api/users/applications").json()
    last = admin.get("/api/users/applications", params={"offset": 100, "limit": 50}).json()

    assert (len(first["items"]), first["total"]) == (50, 130)
    assert (first["offset"], first["limit"]) == (0, 50)
    assert [item["username"] for item in last["items"]][0] == "applicant0100"
    assert len(last["items"]) == 30 and last["total"] == 130
    assert function.asked[-2:] == [
        {"action": "list-applications", "first": 0, "max": 50},
        {"action": "list-applications", "first": 100, "max": 50},
    ]


def test_a_search_is_passed_on_as_a_part_of_a_login_name(admin, function):
    function.apply(ZHANG, "zhangsan")
    function.apply(LI, "lisi")
    body = admin.get("/api/users/applications", params={"q": " Zhang "}).json()
    assert [item["username"] for item in body["items"]] == ["zhangsan"] and body["total"] == 1
    assert function.asked[-1]["search"] == "zhang"


@pytest.mark.parametrize("params", [
    {"limit": 0}, {"limit": 101}, {"offset": -1}, {"q": "zhang san"}, {"q": "%"}, {"q": "a" * 33},
])
def test_a_page_the_provider_does_not_answer_asks_nobody(admin, function, params):
    assert admin.get("/api/users/applications", params=params).status_code == 422
    assert function.asked == []


def test_deciding_one_reads_that_one_and_not_the_list(admin, function):
    _many(function, 120)
    function.apply(ZHANG, "zhangsan")

    assert admin.post(f"/api/users/applications/{ZHANG}/reject").status_code == 200
    function.apply(LI, "lisi")
    assert admin.post(f"/api/users/applications/{LI}/approve", json={}).status_code == 200

    assert [event for event in function.asked if event["action"] == "list-applications"] == [
        {"action": "list-applications", "id": ZHANG},
        {"action": "list-applications", "id": LI},
    ]


def test_several_are_rejected_in_one_call(admin, function):
    ids = _many(function, 3)
    function.kept.add(ids[1])
    named = [{"id": i, "username": function.waiting[i]["username"]} for i in ids]

    response = admin.post("/api/users/applications/reject",
                          json={"applications": named + [{"id": ZHANG, "username": "zhangsan"}]})

    assert response.status_code == 200
    body = response.json()
    assert body["rejected"] == [named[0], named[2]]
    assert body["not_found"] == [{"id": ZHANG, "username": "zhangsan"}]
    assert [(entry["id"], "signed in before" in entry["why"]) for entry in body["refused"]] == [
        (ids[1], True)
    ]
    assert function.asked[-1]["action"] == "reject-applications"
    assert function.asked[-1]["by"] == ADMIN["username"]
    assert set(function.waiting) == {ids[1]}


@pytest.mark.parametrize("body", [
    {"applications": []},
    {"applications": [{"id": ZHANG}]},
    {"applications": [{"id": "../x", "username": "zhangsan"}]},
    {"applications": [{"id": ZHANG, "username": "zhangsan", "groups": []}]},
    {"applications": [{"id": ZHANG, "username": "zhangsan"}] * 2},
    {"applications": [{"id": f"a{i}", "username": "x1y"} for i in range(101)]},
    {"ids": [ZHANG]},
])
def test_a_malformed_batch_asks_nobody(admin, function, body):
    assert admin.post("/api/users/applications/reject", json=body).status_code == 422
    assert function.asked == []


def test_an_identity_function_older_than_the_console_is_said_to_be(admin, function):
    """During an upgrade the console may be newer than the identity stack for a while: a
    function that reads every application at once refuses a page and knows no batch. The
    administrator is told to update the identity stack; nothing is changed."""
    function.apply(ZHANG, "zhangsan")
    function.older = True
    for response in (
        admin.get("/api/users/applications"),
        admin.post(f"/api/users/applications/{ZHANG}/reject"),
        admin.post("/api/users/applications/reject",
                   json={"applications": [{"id": ZHANG, "username": "zhangsan"}]}),
    ):
        assert response.status_code == 409
        assert response.json()["code"] == "applications.function_outdated"
        assert "identity stack" in response.json()["message"]
    assert ZHANG in function.waiting


# ─── the offer keeps up with the provider ────────────────────────────────────────


def _closed(provider) -> None:
    provider.discovery_overrides = {"prompt_values_supported": ["none", "login", "consent"]}


def _status_asking_nobody(browser, provider) -> str | None:
    calls = len(provider.calls)
    answer = browser.get("/api/auth/status").json()["apply_url"]
    assert len(provider.calls) == calls, "the public status route asked the provider"
    return answer


def test_a_page_the_provider_opened_is_offered_without_anybody_starting_a_sign_in(
        browser, provider):
    """A process that last heard from the provider while its page was closed asks again on
    its own, not only at the start of a sign-in: once the provider's metadata lists
    `prompt=create` the sign-in page offers "apply for an account". Somebody who only wants
    to apply starts no sign-in."""
    _closed(provider)
    assert browser.get("/api/auth/oidc/login").status_code == 302
    assert _status_asking_nobody(browser, provider) is None
    provider.discovery_overrides = {}  # an operator opens the page, or applications were decided

    assert idp_applications.refresh_offer(get_settings()) is True

    assert _status_asking_nobody(browser, provider) == "/api/auth/oidc/apply"


def test_a_page_the_provider_closed_stops_being_offered_the_same_way(browser, provider):
    assert idp_applications.refresh_offer(get_settings()) is True
    assert _status_asking_nobody(browser, provider) == "/api/auth/oidc/apply"
    _closed(provider)
    assert idp_applications.refresh_offer(get_settings()) is True
    assert _status_asking_nobody(browser, provider) is None


@pytest.mark.parametrize("heard_before", [True, False])
def test_a_provider_that_cannot_be_asked_changes_nothing_and_the_sign_in_page_still_opens(
        browser, provider, monkeypatch, heard_before):
    """An outage must not take the sign-in page away: the status route asks nobody, and a
    pass that gets no answer keeps what the provider last said (the offer stands when it
    never said anything)."""
    if heard_before:
        _closed(provider)
        assert browser.get("/api/auth/oidc/login").status_code == 302
    asked: list[str] = []

    def down(settings, url, form=None):
        asked.append(url)
        raise oidc.OidcError(oidc.CODE_UNAVAILABLE, "The identity provider cannot be reached")

    monkeypatch.setattr(oidc, "_fetch", down)

    assert idp_applications.refresh_offer(get_settings()) is False
    assert len(asked) == 1

    status = browser.get("/api/auth/status")
    assert status.status_code == 200 and len(asked) == 1
    assert status.json()["sso_login_url"] == "/api/auth/oidc/login"
    assert status.json()["apply_url"] == (None if heard_before else "/api/auth/oidc/apply")


def test_the_pass_runs_at_once_and_then_at_its_interval_on_its_own_thread(
        browser, provider, monkeypatch):
    """The interval is the longest the sign-in page lags behind the provider."""
    assert 15 <= idp_applications.OfferWatch.INTERVAL_S <= 120
    _closed(provider)
    assert browser.get("/api/auth/oidc/login").status_code == 302
    passes: list[int] = []
    real = idp_applications.refresh_offer

    def refresh(settings) -> bool:
        passes.append(len(passes))
        if len(passes) == 1:
            raise RuntimeError("something unexpected")
        if len(passes) == 3:
            provider.discovery_overrides = {}
        return real(settings)

    monkeypatch.setattr(idp_applications, "refresh_offer", refresh)
    watch = idp_applications.OfferWatch()
    monkeypatch.setattr(watch, "INTERVAL_S", 0.05)
    assert watch.start(get_settings()) is True
    try:
        assert watch.start(get_settings()) is False  # one per process
        deadline = time.monotonic() + 10
        while len(passes) < 4 and time.monotonic() < deadline:
            threading.Event().wait(0.05)
    finally:
        watch.stop()
    assert len(passes) >= 4, "the pass did not outlive a bad one"
    assert _status_asking_nobody(browser, provider) == "/api/auth/oidc/apply"
    settled = len(passes)
    threading.Event().wait(0.2)
    assert len(passes) == settled, "a stopped watch went on asking"


def test_the_first_pass_does_not_wait_for_the_interval(browser, provider, monkeypatch):
    """A restarted backend knows nothing: it asks at once instead of offering a closed page
    for a whole interval."""
    _closed(provider)
    watch = idp_applications.OfferWatch()
    monkeypatch.setattr(watch, "INTERVAL_S", 3600.0)
    assert watch.start(get_settings()) is True
    try:
        deadline = time.monotonic() + 10
        while oidc.known_provider(get_settings()) is None and time.monotonic() < deadline:
            threading.Event().wait(0.02)
    finally:
        watch.stop()
    assert _status_asking_nobody(browser, provider) is None


@pytest.mark.parametrize("env", [
    {"LAUNCHPAD_OIDC_APPLICATIONS_FUNCTION": ""},
    {"LAUNCHPAD_OIDC_PROVIDER": "generic"},
    {"LAUNCHPAD_OIDC_ISSUER": ""},
])
def test_no_pass_runs_where_nobody_applies_through_the_console(monkeypatch, app, provider, env):
    with _reconfigured(monkeypatch, **env):
        assert idp_applications.OfferWatch().start(get_settings()) is False
    assert provider.calls == []


def test_the_hub_starts_the_pass_with_its_other_background_work(monkeypatch, app):
    started = []
    monkeypatch.setattr(idp_applications.watch, "start",
                        lambda settings: started.append(settings.oidc_issuer))
    with TestClient(create_app(resume_jobs=True)):
        pass
    assert started == [ISSUER]
