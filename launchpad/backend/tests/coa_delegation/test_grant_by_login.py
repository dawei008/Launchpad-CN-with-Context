"""A data domain's grant by login name (`services/login_grants.py`).

The Permissions page of somebody who may not read the console's accounts — a data domain's
owner who is not one of the console's administrators — sends a login name here. The back
end finds the ACTIVE account with it and sends the data service the grant as the caller,
with the caller's own token, under the address the data service knows that person by: the
mailbox, or the made-up address of an account without one. What the caller may learn is
held small: the answer carries the grant's identifier and no address, a login name no
active account has is one answer whatever the reason, every call counts and is logged.
"""

from __future__ import annotations

import http.server
import logging
import re
import threading
from datetime import UTC, datetime, timedelta

import jwt
import pytest

from app.core.config import get_settings
from app.services import data_pages, identity_provider, login_grants
from tests import oidc_fakes
from tests.coa_delegation.conftest import ADA, BOB, signed_in, sso, user_of
from tests.coa_delegation.test_data_pages import patch_user

SCOPE = "coa-console"
AUDIENCE = identity_provider.KeycloakProvider.CONSOLE_AUDIENCE
ENTRY = "https://entry.example.com:8443"
_REAL_SEND = login_grants._send  # before any fixture replaces it
PAGE = {data_pages.ANTI_FORGERY_HEADER: data_pages.ANTI_FORGERY_VALUE}
CAROL = {"sub": "sub-carol", "email": "carol@platform.invalid", "preferred_username": "carol",
         "sid": "sid-c"}
DAN = {"sub": "sub-dan", "email": "dan@acme-corp.com", "preferred_username": "dan",
       "sid": "sid-d"}


# COA's authorizer refusing a caller who may not grant on the data domain (the entry asks it
# before anything is read of the body)
DENIED = login_grants.Answer(403, {"message": "User is not authorized to access this resource"})


class Entry:
    """COA's entry as the back end reaches it: every request kept, one answer per call. Its
    authorizer comes first (``denies``), then the grants handler, which refuses a body
    without a principal and a role (400) before it writes anything."""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.answers: list[login_grants.Answer] = []
        self.denies = False

    def __call__(self, url, body, token, _settings):
        self.sent.append({"url": url, "body": body, "token": token})
        if self.answers:
            return self.answers.pop(0)
        if self.denies:
            return DENIED
        if "principalId" not in body or "role" not in body:
            return login_grants.Answer(
                400, {"message": "principalType, principalId, and role are required"})
        # the shape of COA's `CreateGrant` answer (`grants/create_handler.py`)
        return login_grants.Answer(201, {"grant": {
            "grantId": "g-new", "namespaceId": "ns-1", "principalType": "User",
            "principalId": body["principalId"], "role": body["role"],
            "grantedBy": "ada@acme-corp.com", "grantedAt": "2026-12-10T00:00:00Z"}})


@pytest.fixture(autouse=True)
def entry(provider, monkeypatch, tmp_path):
    """A console with data pages: the provider knows the console's scope and the host wrote
    the entry's address where nginx reads it."""
    provider.scope_audiences = {SCOPE: AUDIENCE}
    provider.sign_in_scopes_matter = True
    (tmp_path / login_grants.ENTRY_FILE).write_text(f"COA_ENTRY_ORIGIN={ENTRY}\n")
    monkeypatch.setenv("LAUNCHPAD_DATA_PAGES_DIR", str(tmp_path))
    get_settings.cache_clear()
    fake = Entry()
    monkeypatch.setattr(login_grants, "_send", fake)
    data_pages.reset_cache()
    login_grants.reset()
    yield fake
    data_pages.reset_cache()
    login_grants.reset()


def grant(client, login: str, namespace: str = "ns-1", headers=PAGE, **fields):
    return client.post(f"/api/data-grants/{namespace}/by-login",
                       json={"login": login, "role": "data-analyst", **fields}, headers=headers)


def subject_of(provider, token: str) -> str:
    return jwt.decode(token, provider.key.public_key(), algorithms=["RS256"],
                      audience=AUDIENCE, issuer=oidc_fakes.ISSUER)["sub"]


def accounts(app, provider, admin, *claims):
    """Approved accounts for `claims`, each signed in once and then left alone."""
    from tests.coa_delegation.conftest import console

    for one in claims:
        with console(app) as client:
            signed_in(client, provider, admin, one)


# ─── what the data service is sent ─────────────────────────────────────────────


def test_a_login_name_is_granted_to_the_accounts_mailbox_as_the_caller(
    app, browser, provider, admin, entry
):
    accounts(app, provider, admin, BOB)
    signed_in(browser, provider, admin, ADA)
    response = grant(browser, "Bob", table_allowlist=["orders"],
                     column_denylist={"orders": ["phone"]}, allowed_metrics=["revenue"])
    assert response.status_code == 201, response.text
    [sent] = entry.sent
    assert sent["url"] == f"{ENTRY}/api/namespaces/ns-1/grants"
    assert sent["body"] == {
        "principalType": "User", "principalId": BOB["email"], "role": "data-analyst",
        "tableAllowlist": ["orders"], "columnDenylist": {"orders": ["phone"]},
        "allowedMetrics": ["revenue"],
    }
    # the caller's own token: the data service decides whether SHE may grant there
    assert subject_of(provider, sent["token"]) == ADA["sub"]


def test_an_account_without_a_mailbox_is_granted_to_the_address_it_is_known_by(
    app, browser, provider, admin, entry
):
    accounts(app, provider, admin, CAROL)
    signed_in(browser, provider, admin, ADA)
    assert grant(browser, "carol").status_code == 201
    assert entry.sent[0]["body"]["principalId"] == "carol@platform.invalid"


def test_the_answer_says_granted_and_nothing_of_the_data_services_answer(
    app, browser, provider, admin, entry
):
    """The data service's grant id is built from the principal (base64 of the key), so it
    is withheld with the rest."""
    accounts(app, provider, admin, BOB)
    signed_in(browser, provider, admin, ADA)
    response = grant(browser, "bob")
    assert response.json() == {"granted": True}
    assert BOB["email"] not in response.text and "g-new" not in response.text


def test_an_empty_restriction_goes_to_the_data_service_as_it_came(
    app, browser, provider, admin, entry
):
    """The data service reads an empty ``tableAllowlist`` / ``allowedMetrics`` as "none"
    (`grants/create_handler.py`); left out, the grant would carry no restriction at all."""
    accounts(app, provider, admin, BOB)
    signed_in(browser, provider, admin, ADA)
    assert grant(browser, "bob", table_allowlist=[], column_denylist={},
                 allowed_metrics=[]).status_code == 201
    assert entry.sent[0]["body"] == {
        "principalType": "User", "principalId": BOB["email"], "role": "data-analyst",
        "tableAllowlist": [], "columnDenylist": {}, "allowedMetrics": []}
    grant(browser, "bob")
    assert set(entry.sent[1]["body"]) == {"principalType", "principalId", "role"}


@pytest.mark.parametrize("extra", [{"principal_id": "x@y.z"}, {"principalId": "x@y.z"},
                                   {"principal_type": "Group"}, {"clientToken": "t"},
                                   {"tableAllowlist": ["orders"]}])
def test_only_the_role_and_the_restrictions_are_taken_from_the_page(
    app, browser, provider, admin, entry, extra
):
    accounts(app, provider, admin, BOB)   # bob exists: the refusal is the body's, not his
    signed_in(browser, provider, admin, ADA)
    response = grant(browser, "bob", **extra)
    assert response.status_code == 422
    assert response.json()["code"] == "validation.invalid_request"
    assert entry.sent == []


@pytest.mark.parametrize("login", ["bob@acme-corp.com", "bob ", " bob", "b ob"])
def test_an_address_or_a_name_with_spaces_is_not_a_login_name(
    app, browser, provider, admin, entry, login
):
    """An address is the page's to send to the data service itself."""
    accounts(app, provider, admin, BOB)
    signed_in(browser, provider, admin, ADA)
    response = grant(browser, login)
    assert response.status_code == 422
    assert response.json()["code"] == "validation.invalid_request"
    assert entry.sent == []


# ─── a login name no active account has ───────────────────────────────────────


def _waiting(app, provider, claims):
    from tests.coa_delegation.conftest import console

    with console(app) as client:
        assert sso(client, provider, **claims).status_code == 302  # first sign-in: pending


def _dan_in(state, app, provider, admin):
    if state == "pending":
        _waiting(app, provider, DAN)
    elif state != "unknown":
        accounts(app, provider, admin, DAN)
        dan = user_of(DAN["sub"])
        if state == "disabled":
            patch_user(dan.id, status="disabled")
        else:
            patch_user(dan.id, expires_at=datetime.now(UTC) - timedelta(days=1))


STATES = ["unknown", "pending", "disabled", "expired"]


@pytest.mark.parametrize("state", STATES)
def test_a_login_name_no_active_account_has_is_one_answer_and_names_nobody(
    app, browser, provider, admin, entry, state
):
    _dan_in(state, app, provider, admin)
    signed_in(browser, provider, admin, ADA)
    response = grant(browser, "dan")
    assert response.status_code == 422, response.text
    assert response.json()["code"] == login_grants.CODE_LOGIN_UNKNOWN
    assert response.json()["message"] == "No active console account has the login name dan"
    assert DAN["email"] not in response.text
    # the data service was asked as the caller, with a body that names nobody
    [sent] = entry.sent
    assert sent["body"] == login_grants.NOBODY
    assert subject_of(provider, sent["token"]) == ADA["sub"]
    assert DAN["email"] not in repr(entry.sent)


@pytest.mark.parametrize("state", STATES)
def test_somebody_who_may_not_grant_cannot_tell_a_known_login_name_from_an_unknown_one(
    app, browser, provider, admin, entry, state
):
    """The data service's authorizer answers both, before it reads the body."""
    accounts(app, provider, admin, BOB)
    _dan_in(state, app, provider, admin)
    signed_in(browser, provider, admin, ADA)
    entry.denies = True
    known, unknown = grant(browser, "bob"), grant(browser, "dan")
    assert (known.status_code, known.json()) == (unknown.status_code, unknown.json())
    assert known.status_code == 403 and known.json()["code"] == login_grants.CODE_REFUSED


@pytest.mark.parametrize("answer", [login_grants.Answer(201, {"grant": {"grantId": "g"}}),
                                    login_grants.Answer(200, None),
                                    login_grants.Answer(302, None)])
def test_a_body_that_names_nobody_is_never_answered_as_granted(
    browser, provider, admin, entry, answer
):
    signed_in(browser, provider, admin, ADA)
    entry.answers = [answer]
    response = grant(browser, "nobody")
    assert response.status_code == 502 and "granted" not in response.text


# ─── what the data service answers ─────────────────────────────────────────────


def test_a_grant_the_data_service_refuses_is_its_refusal_without_the_address(
    app, browser, provider, admin, entry
):
    accounts(app, provider, admin, BOB)
    signed_in(browser, provider, admin, ADA)
    entry.answers = [login_grants.Answer(403, {"message": "Access denied"}),
                     login_grants.Answer(409, {"message": f"{BOB['email'].upper()} has it"})]
    response = grant(browser, "bob")
    assert response.status_code == 403
    assert response.json()["code"] == login_grants.CODE_REFUSED
    assert response.json()["message"] == "Access denied"
    again = grant(browser, "bob")
    assert again.status_code == 409 and again.json()["message"] == "… has it"
    assert BOB["email"] not in response.text + again.text


def test_a_token_the_entry_refuses_is_traded_once_more(app, browser, provider, admin, entry):
    accounts(app, provider, admin, BOB)
    signed_in(browser, provider, admin, ADA)
    entry.answers = [login_grants.Answer(401, {"message": "Unauthorized"})]
    traded = len(provider.refreshes)
    assert grant(browser, "bob").status_code == 201
    assert len(entry.sent) == 2
    assert len(provider.refreshes) == traded + 2   # the first token, then a new one


def test_a_second_refusal_of_the_sign_in_does_not_end_the_console_session(
    app, browser, provider, admin, entry
):
    accounts(app, provider, admin, BOB)
    signed_in(browser, provider, admin, ADA)
    entry.answers = [login_grants.Answer(401, None), login_grants.Answer(401, None)]
    response = grant(browser, "bob")
    assert response.status_code == 409
    assert response.json()["code"] == login_grants.CODE_SIGN_IN_AGAIN
    assert browser.get("/api/auth/status").json()["authenticated"] is True


def test_a_host_without_data_pages_has_nothing_to_grant_in(
    browser, provider, admin, entry, monkeypatch, tmp_path
):
    monkeypatch.setenv("LAUNCHPAD_DATA_PAGES_DIR", str(tmp_path / "none"))
    get_settings.cache_clear()
    signed_in(browser, provider, admin, ADA)
    response = grant(browser, "bob")
    assert response.status_code == 503
    assert response.json()["code"] == login_grants.CODE_UNAVAILABLE
    assert entry.sent == []


@pytest.mark.parametrize("text", ["", "COA_ENTRY_ORIGIN=http://entry.example.com\n",
                                  "COA_ENTRY_ORIGIN=https://entry.example.com/path\n"])
def test_only_an_https_origin_is_taken_for_the_entry(tmp_path, text):
    (tmp_path / login_grants.ENTRY_FILE).write_text(text)
    settings = get_settings().model_copy(update={"data_pages_dir": str(tmp_path)})
    assert login_grants.entry_origin(settings) is None


# ─── who may ask, and how often ───────────────────────────────────────────────


def test_every_call_counts_found_or_not(app, browser, provider, admin, entry, monkeypatch):
    monkeypatch.setattr(login_grants, "MAX_PER_WINDOW", 3)
    accounts(app, provider, admin, BOB)
    signed_in(browser, provider, admin, ADA)
    assert [grant(browser, name).status_code for name in ("nobody", "bob", "x")] == [422, 201, 422]
    limited = grant(browser, "bob")
    assert limited.status_code == 429
    assert limited.json()["code"] == login_grants.CODE_RATE_LIMITED
    assert len(entry.sent) == 3   # the three counted, none after


def test_each_call_is_logged_without_the_address_or_the_token(
    app, browser, provider, admin, entry, caplog
):
    accounts(app, provider, admin, BOB)
    ada = signed_in(browser, provider, admin, ADA)
    with caplog.at_level(logging.INFO, logger="launchpad.data_grants"):
        grant(browser, "bob", namespace="ns-7")
        grant(browser, "nobody", namespace="ns-7")
    lines = [r.getMessage() for r in caplog.records if r.name == "launchpad.data_grants"]
    assert lines == [
        f'data grant by login name: user_id={ada.id} namespace=ns-7 login="bob" '
        "outcome=data_service_201",
        f'data grant by login name: user_id={ada.id} namespace=ns-7 login="nobody" '
        "outcome=login_unknown_400",
    ]
    assert BOB["email"] not in caplog.text and entry.sent[0]["token"] not in caplog.text


def test_the_built_in_administrator_cannot_grant_as_anybody(admin, entry):
    response = grant(admin, "bob")
    assert response.status_code == 403
    assert response.json()["code"] == data_pages.CODE_NO_IDENTITY
    assert entry.sent == []


def test_without_a_session_nothing_is_asked(browser, entry):
    assert grant(browser, "bob").status_code == 401
    assert entry.sent == []


@pytest.mark.parametrize("headers", [
    {}, {data_pages.ANTI_FORGERY_HEADER: "retry"},
    {**PAGE, "Origin": "https://elsewhere.example"},
    {**PAGE, "Sec-Fetch-Site": "same-site"},
])
def test_only_the_consoles_own_page_may_send_it(app, browser, provider, admin, entry, headers):
    accounts(app, provider, admin, BOB)
    signed_in(browser, provider, admin, ADA)
    response = grant(browser, "bob", headers=headers)
    assert response.status_code == 403
    assert response.json()["code"] == data_pages.CODE_CROSS_SITE
    assert entry.sent == []


@pytest.mark.parametrize("namespace", ["a%20b", "%2A", "%2e%2e", ".hidden", "a" * 129, "ns%3Fx"])
def test_a_namespace_id_is_sent_only_in_the_shape_the_data_service_writes(
    app, browser, provider, admin, entry, namespace
):
    accounts(app, provider, admin, BOB)
    signed_in(browser, provider, admin, ADA)
    response = grant(browser, "bob", namespace=namespace)
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "validation.invalid_request"
    assert entry.sent == []


def test_the_namespace_id_is_escaped_into_the_address_whatever_the_shape_check_lets_through(
    app, browser, provider, admin, entry, monkeypatch
):
    """The two hold for each other: the shape check keeps out what would need escaping, and
    the address is escaped anyway."""
    monkeypatch.setattr(login_grants, "NAMESPACE_ID", re.compile(r".+"))
    accounts(app, provider, admin, BOB)
    signed_in(browser, provider, admin, ADA)
    grant(browser, "bob", namespace="a%3Fb%23c%20d")
    assert entry.sent[0]["url"] == f"{ENTRY}/api/namespaces/a%3Fb%23c%20d/grants"


def test_the_route_is_a_signed_in_members_and_belongs_to_no_workspace():
    from app.core.route_policy import (
        BUSINESS_USER_WRITES,
        MEMBER,
        ROUTE_POLICY,
        WORKSPACE_EXEMPT,
    )

    route = ("POST", "/api/data-grants/{namespace_id}/by-login")
    assert ROUTE_POLICY[route] == MEMBER
    assert route in BUSINESS_USER_WRITES  # the data service decides; a business user owns domains
    assert route in WORKSPACE_EXEMPT


# ─── what counts as granted, and where the token may go ────────────────────────


@pytest.mark.parametrize("answer", [
    login_grants.Answer(200, None), login_grants.Answer(204, None),
    login_grants.Answer(200, {"message": "Access denied"}), login_grants.Answer(201, None),
    login_grants.Answer(201, {"grantId": "g"}), login_grants.Answer(302, None),
    login_grants.Answer(307, {"grant": {"grantId": "g"}}),
    # a 2xx other than 201 carrying a grant object: not the answer the data service gives to
    # a grant it wrote
    login_grants.Answer(200, {"grant": {"grantId": "g"}}),
    login_grants.Answer(202, {"grant": {"grantId": "g"}}),
    login_grants.Answer(204, {"grant": {"grantId": "g"}}),
])
def test_only_the_data_services_grant_is_answered_as_granted(
    app, browser, provider, admin, entry, answer
):
    """A 2xx that is not the data service's written grant (a page, an empty answer) and a
    redirect are no grant."""
    accounts(app, provider, admin, BOB)
    signed_in(browser, provider, admin, ADA)
    entry.answers = [answer]
    response = grant(browser, "bob")
    assert response.status_code == 502, response.text
    assert response.json()["code"] == login_grants.CODE_REFUSED
    assert "granted" not in response.text and BOB["email"] not in response.text


class _Recorder(http.server.BaseHTTPRequestHandler):
    """A local server: `/redirect` answers 302 to `/elsewhere`, which records what reached it."""

    reached: list[dict] = []

    def log_message(self, *_args):
        pass

    def _answer(self):
        if self.path.startswith("/redirect"):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        _Recorder.reached.append({"path": self.path,
                                  "authorization": self.headers.get("Authorization")})
        body = b'{"grant": {"grantId": "g"}}'
        self.send_response(201)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _answer  # noqa: N815


def test_a_redirect_is_not_followed_with_the_callers_token(monkeypatch):
    """The real `_send`: a 3xx comes back as it is; nothing goes to where it points, and no
    proxy from the environment is used."""
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:9")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    _Recorder.reached = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Recorder)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        answer = _REAL_SEND(f"http://127.0.0.1:{server.server_port}/redirect",
                            {"role": "data-analyst"}, "the-callers-token", get_settings())
    finally:
        server.shutdown()
        server.server_close()
    assert answer.status == 302
    assert _Recorder.reached == []


def test_a_call_for_which_no_token_can_be_had_is_logged_and_keeps_the_console_session(
    app, browser, provider, admin, entry, caplog
):
    """The provider ended the person's session there: the data pages' "sign in again", which
    is not a 401 (that would send the console to its sign-in page)."""
    accounts(app, provider, admin, BOB)
    ada = signed_in(browser, provider, admin, ADA)
    provider.ended.add(ADA["sid"])
    data_pages.reset_cache()
    with caplog.at_level(logging.INFO, logger="launchpad.data_grants"):
        response = grant(browser, "bob")
    assert response.status_code == 409
    assert response.json()["code"] == login_grants.CODE_SIGN_IN_AGAIN
    assert entry.sent == []
    lines = [r.getMessage() for r in caplog.records if r.name == "launchpad.data_grants"]
    assert len(lines) == 1 and f"user_id={ada.id}" in lines[0] and 'login="bob"' in lines[0]
    assert "outcome=data_service_no_token_" in lines[0]


def test_a_data_service_that_cannot_be_reached_is_logged(
    app, browser, provider, admin, entry, monkeypatch, caplog
):
    accounts(app, provider, admin, BOB)
    ada = signed_in(browser, provider, admin, ADA)

    def unreachable(*_args):
        raise OSError("connection refused")

    monkeypatch.setattr(login_grants, "_send", unreachable)
    with caplog.at_level(logging.INFO, logger="launchpad.data_grants"):
        response = grant(browser, "bob")
    assert response.status_code == 503
    assert response.json()["code"] == login_grants.CODE_UNAVAILABLE
    lines = [r.getMessage() for r in caplog.records if r.name == "launchpad.data_grants"
             and r.getMessage().startswith("data grant by login name")]
    assert lines == [f'data grant by login name: user_id={ada.id} namespace=ns-1 login="bob" '
                     "outcome=data_service_unreachable"]
