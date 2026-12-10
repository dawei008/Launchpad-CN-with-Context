"""Unified sign-in end to end inside the process: the real routes, cookies, code exchange
and token validation against a fake provider (`tests/oidc_fakes.py`).

Contract: `docs/cn/interfaces/users-and-ownership.md` §9.
"""

from __future__ import annotations

import io
import json
import pathlib
import time
import urllib.parse
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.main import create_app
from app.models.ledger import OidcSession, User
from app.routers import auth
from app.services import identity_provider, idp_directory, oidc
from tests import accounts, oidc_fakes
from tests.oidc_fakes import CLIENT_ID, CLIENT_SECRET, CONSOLE, ISSUER, REDIRECT_URI

ADMIN = {"username": "operator", "password": "s3cret-pass"}
ADA = {"sub": "sub-ada", "email": "ada@acme.example", "preferred_username": "ada", "sid": "sid-a"}
BOB = {"sub": "sub-bob", "email": "bob@acme.example", "preferred_username": "bob", "sid": "sid-b"}


@pytest.fixture
def provider(monkeypatch) -> oidc_fakes.FakeProvider:
    yield oidc_fakes.FakeProvider().install(monkeypatch)
    oidc.reset_cache()


@pytest.fixture
def app(monkeypatch, provider):
    monkeypatch.setenv("LAUNCHPAD_AUTH_USERNAME", ADMIN["username"])
    monkeypatch.setenv("LAUNCHPAD_AUTH_PASSWORD", ADMIN["password"])
    monkeypatch.setenv("LAUNCHPAD_PUBLIC_BASE_URL", CONSOLE)
    monkeypatch.setenv("LAUNCHPAD_OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("LAUNCHPAD_OIDC_CLIENT_SECRET", CLIENT_SECRET)
    get_settings.cache_clear()
    yield create_app()
    get_settings.cache_clear()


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


def _start(client, next_path: str | None = None):
    params = {} if next_path is None else {"next": next_path}
    response = client.get("/api/auth/oidc/login", params=params)
    assert response.status_code == 302, response.text
    return response


def _sso(client, provider, next_path: str | None = None, **claims):
    """One full sign-in at the provider; returns the callback's response."""
    start = _start(client, next_path)
    query = provider.authorize(start.headers["location"], **claims)
    return client.get("/api/auth/oidc/callback", params=query)


def _state(start) -> str:
    query = urllib.parse.urlsplit(start.headers["location"]).query
    return dict(urllib.parse.parse_qsl(query))["state"]


def _tx_cookie(start) -> str:
    """The name of the transaction cookie a sign-in's start set."""
    return auth.oidc_tx_cookie(_state(start))


def _transactions_set(response) -> dict[str, str]:
    """The transaction cookies a response sets or clears, `{name: Set-Cookie line}`."""
    prefix = f"{auth.OIDC_TX_COOKIE}_"
    return {name: line for name, line in _set_cookies(response).items() if name.startswith(prefix)}


def _failure(response) -> str:
    """The `auth_error` code a refused sign-in redirects the browser back with."""
    assert response.status_code == 302, response.text
    location = urllib.parse.urlsplit(response.headers["location"])
    assert location.path == "/" and not location.netloc
    return urllib.parse.parse_qs(location.query)["auth_error"][0]


def _user(sub: str) -> User | None:
    db = SessionLocal()
    try:
        row = db.query(User).filter(User.idp_subject == sub).one_or_none()
        if row is not None:
            db.expunge(row)
        return row
    finally:
        db.close()


def _approve(admin, sub: str, **patch) -> dict:
    body = {"status": "active", "workspace_ids": [DEFAULT_WORKSPACE_ID], **patch}
    response = admin.patch(f"/api/users/{_user(sub).id}", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def _signed_in(client, provider, admin, claims=ADA):
    """`claims`' identity with an approved account and a live session on `client`."""
    assert _failure(_sso(client, provider, **claims)) == "auth.account_pending"
    _approve(admin, claims["sub"])
    response = _sso(client, provider, **claims)
    assert response.status_code == 302 and response.headers["location"] == "/", response.text
    return _user(claims["sub"])


def _set_cookies(response) -> dict[str, str]:
    """`{cookie name: full Set-Cookie line}` of a response."""
    return {line.split("=", 1)[0]: line for line in response.headers.get_list("set-cookie")}


# ─── what the console advertises ───────────────────────────────────────────────


def test_status_is_never_answered_from_a_cache(browser, provider, admin):
    for client in (browser, admin):
        assert client.get("/api/auth/status").headers["cache-control"] == "no-store"
    _signed_in(browser, provider, admin)
    assert browser.get("/api/auth/status").headers["cache-control"] == "no-store"


def test_status_names_the_provider_sign_in_and_nothing_about_registration(browser):
    # (no applications function is configured here: nobody applies through this console;
    # tests/test_account_applications.py has the deployment where they do)
    assert browser.get("/api/auth/status").json() == {
        "auth_required": True,
        "authenticated": False,
        "sso_login_url": "/api/auth/oidc/login",
        "apply_url": None,
        "session_ended": None,
        "username": None,
        "user_id": None,
        "role": None,
        "email": None,
        "account_expires_at": None,
        "permissions": [],
    }


def test_without_a_provider_the_routes_do_not_exist(monkeypatch):
    monkeypatch.setenv("LAUNCHPAD_AUTH_PASSWORD", ADMIN["password"])
    get_settings.cache_clear()
    try:
        with TestClient(create_app(), follow_redirects=False) as client:
            assert client.get("/api/auth/status").json()["sso_login_url"] is None
            for response in (
                client.get("/api/auth/oidc/login"),
                client.get("/api/auth/oidc/callback", params={"code": "c", "state": "s"}),
                client.post("/api/auth/oidc/backchannel-logout", data={"logout_token": "t"}),
            ):
                assert response.status_code == 404
                assert response.json()["code"] == "auth.oidc_disabled"
    finally:
        get_settings.cache_clear()


# ─── the browser leg ───────────────────────────────────────────────────────────


def test_login_redirects_to_the_provider_with_code_flow_and_pkce(browser, provider):
    response = _start(browser, "/v2/agents?view=detail&id=a1")
    assert response.headers["cache-control"] == "no-store"
    location = urllib.parse.urlsplit(response.headers["location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == (
        f"{ISSUER}/protocol/openid-connect/auth"
    )
    query = dict(urllib.parse.parse_qsl(location.query))
    assert query["response_type"] == "code"
    assert query["client_id"] == CLIENT_ID
    assert query["redirect_uri"] == REDIRECT_URI
    assert query["scope"] == "openid email profile"
    assert query["code_challenge_method"] == "S256"
    # the provider is asked to make the user enter the password again once the last time
    # is older than a console session may be (its own session lasts for weeks)
    assert query["max_age"] == str(8 * 3600)
    assert len(query["code_challenge"]) == 43  # base64url(SHA-256), no padding
    assert len(query["state"]) >= 32 and len(query["nonce"]) >= 32
    # the client secret is the backend's: it never goes through the browser
    assert CLIENT_SECRET not in response.headers["location"]

    assert list(_transactions_set(response)) == [auth.oidc_tx_cookie(query["state"])]
    cookie = _set_cookies(response)[_tx_cookie(response)]
    assert "HttpOnly" in cookie and "Path=/api/auth" in cookie and "SameSite=lax" in cookie
    assert "Max-Age=600" in cookie
    # encrypted: neither the state nor the nonce is readable in it, let alone the verifier
    value = cookie.split(";", 1)[0].split("=", 1)[1]
    assert query["state"] not in value and query["nonce"] not in value


def test_two_sign_ins_never_share_state_nonce_or_challenge(browser):
    first, second = (
        dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(_start(browser).headers["location"]).query))
        for _ in range(2)
    )
    for name in ("state", "nonce", "code_challenge"):
        assert first[name] != second[name]


def test_the_code_is_exchanged_with_the_secret_and_the_matching_verifier(
    browser, provider, admin
):
    _signed_in(browser, provider, admin)
    forms = [form for url, form in provider.calls if url.endswith("/token")]
    assert len(forms) == 2  # the pending attempt and the approved one
    for form in forms:
        assert form["grant_type"] == "authorization_code"
        assert form["client_id"] == CLIENT_ID and form["client_secret"] == CLIENT_SECRET
        assert form["redirect_uri"] == REDIRECT_URI
        assert 43 <= len(form["code_verifier"]) <= 128
    # (the fake token endpoint itself refuses a verifier that does not hash to the challenge)


# ─── first sign-in waits for an administrator ──────────────────────────────────


def test_first_sign_in_creates_a_pending_member_and_no_session(browser, provider, admin):
    response = _sso(browser, provider, **ADA)
    assert _failure(response) == "auth.account_pending"
    assert auth.COOKIE_NAME not in _set_cookies(response)
    assert browser.get("/api/auth/status").json()["authenticated"] is False
    assert browser.get("/api/agents").status_code == 401

    row = _user("sub-ada")
    assert (row.username, row.email, row.role, row.status) == (
        "ada", "ada@acme.example", "member", "pending"
    )
    assert row.idp_issuer == ISSUER and row.expires_at is None
    listed = admin.get("/api/users", params={"status": "pending"}).json()["items"]
    assert [item["username"] for item in listed] == ["ada"]
    # the provider's subject identifier is not part of the console-facing shape
    assert "idp_subject" not in listed[0] and "sub-ada" not in str(listed[0])

    # asking again changes nothing: still one row, still pending
    assert _failure(_sso(browser, provider, **ADA)) == "auth.account_pending"
    assert admin.get("/api/users").json()["total"] == 1


def test_an_approved_account_signs_in_and_gets_the_console_session(browser, provider, admin):
    assert _failure(_sso(browser, provider, **ADA)) == "auth.account_pending"
    approved = _approve(admin, "sub-ada")
    assert approved["status"] == "active" and approved["workspaces"] == [DEFAULT_WORKSPACE_ID]
    # the validity window starts at approval
    assert approved["days_remaining"] in (89, 90)

    response = _sso(browser, provider, "/v2/chat?agent=a1", **ADA)
    assert response.status_code == 302
    assert response.headers["location"] == "/v2/chat?agent=a1"
    assert response.headers["cache-control"] == "no-store"
    cookies = _set_cookies(response)
    session = cookies[auth.COOKIE_NAME]
    assert "HttpOnly" in session and "SameSite=lax" in session
    assert "Path=/api;" in session + ";"  # narrowed: never sent to anything but /api
    max_age = int(session.split("Max-Age=")[1].split(";")[0])
    assert 0 < max_age <= 8 * 3600
    # the transaction is spent; the handle of the kept ID token is opaque
    spent = _transactions_set(response)
    assert len(spent) == 1 and all('=""' in line for line in spent.values())
    handle = cookies[auth.OIDC_SESSION_COOKIE]
    assert "HttpOnly" in handle and "Path=/api/auth" in handle
    # no token in any cookie: the browser never holds one
    assert "eyJ" not in "".join(cookies.values())

    status = browser.get("/api/auth/status").json()
    row = _user("sub-ada")
    assert status["authenticated"] is True
    assert (status["username"], status["user_id"], status["role"], status["email"]) == (
        "ada", row.id, "member", "ada@acme.example"
    )
    assert row.login_count == 1 and row.last_login_at is not None
    assert browser.get("/api/agents").status_code == 200  # workspace granted at approval
    assert browser.get("/api/users").status_code == 403  # a member, not an administrator


def test_the_session_never_outlives_the_account(browser, provider, admin):
    assert _failure(_sso(browser, provider, **ADA)) == "auth.account_pending"
    soon = (datetime.now(UTC) + timedelta(minutes=10)).isoformat()
    _approve(admin, "sub-ada", expires_at=soon)
    session = _set_cookies(_sso(browser, provider, **ADA))[auth.COOKIE_NAME]
    assert 0 < int(session.split("Max-Age=")[1].split(";")[0]) <= 600


def test_the_same_subject_is_the_same_account_whatever_else_changed(browser, provider, admin):
    row = _signed_in(browser, provider, admin)
    renamed = {**ADA, "email": "Ada.Lovelace@acme.example", "preferred_username": "countess"}
    assert _sso(browser, provider, **renamed).headers["location"] == "/"
    again = _user("sub-ada")
    assert again.id == row.id  # ownership (`created_by` = users.id) follows the person
    assert again.email == "ada.lovelace@acme.example"  # the provider owns the address
    assert again.username == "ada"  # fixed at creation: resources display it
    assert again.login_count == 2
    assert admin.get("/api/users").json()["total"] == 1


def test_an_e_mail_that_belongs_to_another_identity_is_never_adopted(browser, provider, admin):
    _signed_in(browser, provider, admin)
    impostor = {"sub": "sub-other", "email": "ada@acme.example", "preferred_username": "ada2"}
    assert _failure(_sso(browser, provider, **impostor)) == "auth.oidc_identity_conflict"
    assert _user("sub-other") is None
    # and an existing account's address does not move onto a taken one
    with _client(browser.app) as other:
        _signed_in(other, provider, admin, BOB)
        assert _sso(other, provider, **{**BOB, "email": "ada@acme.example"}).headers[
            "location"
        ] == "/"
    assert _user("sub-bob").email == "bob@acme.example"


@pytest.mark.parametrize("email", [None, "", "not-an-address", 42, "a@b", "x" * 200 + "@acme.com"])
def test_an_identity_without_a_usable_e_mail_gets_no_account(browser, provider, email):
    claims = {**ADA, "email": email}
    assert _failure(_sso(browser, provider, **claims)) == "auth.oidc_no_email"
    assert _user("sub-ada") is None


@pytest.mark.parametrize(
    ("preferred", "email", "expected"),
    [
        ("ada", "ada@acme.example", "ada"),  # already fits the rule
        ("ada@acme.example", "ada@acme.example", "ada"),  # the realm uses e-mail as user name
        ("zhang.san+ops_01@acme.example", "zhang.san+ops_01@acme.example", "zhang.sanops_01"),
        (None, "grace.hopper@acme.example", "grace.hopper"),  # no user name claim at all
        ("li", "li@acme.example", "li-user"),  # shorter than three characters
        ("_.-", "x@acme.example", "user-user"),  # nothing usable left
        ("operator", "op@acme.example", "operator-2"),  # the built-in administrator's name
        ("a" * 40, "long@acme.example", "a" * 28),  # room left for a number
    ],
)
def test_the_console_user_name_is_fitted_to_the_rule(browser, provider, preferred, email, expected):
    claims = {
        "sub": "sub-x",
        "email": email,
        "preferred_username": oidc_fakes.ABSENT if preferred is None else preferred,
    }
    assert _failure(_sso(browser, provider, **claims)) == "auth.account_pending"
    assert _user("sub-x").username == expected


def test_a_taken_user_name_is_numbered(browser, provider):
    for index, domain in enumerate(("acme.example", "example.org", "example.net")):
        claims = {"sub": f"sub-{index}", "email": f"alice@{domain}",
                  "preferred_username": f"alice@{domain}"}
        assert _failure(_sso(browser, provider, **claims)) == "auth.account_pending"
    assert [_user(f"sub-{index}").username for index in range(3)] == [
        "alice", "alice-2", "alice-3"
    ]


# ─── where the browser lands ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("asked", "landed"),
    [
        (None, "/"),
        ("/v2/agents?view=detail&id=a1", "/v2/agents?view=detail&id=a1"),
        ("//evil.example/x", "/"),
        ("https://evil.example/", "/"),
        ("/\\evil.example", "/"),
        ("javascript:alert(1)", "/"),
        ("/api/users", "/"),
        ("/v1/agents", "/"),
        ("/ok\r\nSet-Cookie: x=1", "/"),
        ("/" + "a" * 2000, "/"),
    ],
)
def test_next_is_a_console_page_or_the_home_page(browser, provider, admin, asked, landed):
    _signed_in(browser, provider, admin)
    assert _sso(browser, provider, asked, **ADA).headers["location"] == landed


# ─── a callback that is not the answer to our own request ──────────────────────


def test_a_callback_without_a_transaction_is_refused(browser, provider, admin):
    _signed_in(browser, provider, admin)
    with _client(browser.app) as stranger:
        response = stranger.get("/api/auth/oidc/callback", params={"code": "c", "state": "s"})
        assert _failure(response) == "auth.oidc_state_mismatch"
        assert auth.COOKIE_NAME not in _set_cookies(response)


def test_a_forged_callback_is_refused_and_cannot_abort_the_sign_in_in_flight(
    browser, provider, admin
):
    """Another site can make a browser GET the callback with anything in it. That must
    neither sign anyone in nor spend the victim's own transaction: the genuine answer
    from the provider, arriving afterwards, still completes."""
    _signed_in(browser, provider, admin)
    browser.post("/api/auth/logout")
    query = provider.authorize(_start(browser).headers["location"], **ADA)
    exchanges = provider.fetched("/token")
    for forged in (
        {**query, "state": "x" * 32},
        {"code": query["code"]},  # no state at all
        {"error": "access_denied", "state": "x" * 32},  # a refusal nobody at the provider gave
        {"error": "access_denied"},
    ):
        response = browser.get("/api/auth/oidc/callback", params=forged)
        assert _failure(response) == "auth.oidc_state_mismatch"
        assert not _transactions_set(response)  # no transaction is touched
    assert provider.fetched("/token") == exchanges  # no code was ever sent to the provider
    assert browser.get("/api/auth/status").json()["authenticated"] is False
    assert browser.get("/api/auth/oidc/callback", params=query).headers["location"] == "/"
    assert browser.get("/api/auth/status").json()["authenticated"] is True


def test_a_callback_with_the_right_state_but_no_code_spends_the_transaction(browser, provider):
    query = provider.authorize(_start(browser).headers["location"], **ADA)
    response = browser.get("/api/auth/oidc/callback", params={"state": query["state"]})
    assert _failure(response) == "auth.oidc_state_mismatch"
    assert '=""' in _set_cookies(response)[auth.oidc_tx_cookie(query["state"])]
    assert _failure(browser.get("/api/auth/oidc/callback", params=query)) == (
        "auth.oidc_state_mismatch"
    )


def test_replaying_a_callback_url_does_not_sign_in_again(browser, provider, admin):
    _signed_in(browser, provider, admin)
    browser.post("/api/auth/logout")
    query = provider.authorize(_start(browser).headers["location"], **ADA)
    assert browser.get("/api/auth/oidc/callback", params=query).headers["location"] == "/"
    browser.post("/api/auth/logout")
    replay = browser.get("/api/auth/oidc/callback", params=query)
    assert _failure(replay) == "auth.oidc_state_mismatch"
    assert browser.get("/api/auth/status").json()["authenticated"] is False


def test_sign_ins_started_side_by_side_each_finish_at_their_own_page(browser, provider, admin):
    """Several tabs opened without a session start a sign-in each, at once: every callback
    finds its own transaction by its `state`, lands where its tab was going and spends only
    its own cookie."""
    _signed_in(browser, provider, admin)
    browser.post("/api/auth/logout")
    pages = ["/v2/agents", "/v2/chat?agent=a1", "/v2/settings/users", "/v2/eval"]
    answers = [
        provider.authorize(_start(browser, page).headers["location"], **ADA) for page in pages
    ]
    assert len({auth.oidc_tx_cookie(answer["state"]) for answer in answers}) == len(pages)
    for page, answer in reversed(list(zip(pages, answers, strict=True))):  # in any order
        response = browser.get("/api/auth/oidc/callback", params=answer)
        assert response.headers["location"] == page
        assert list(_transactions_set(response)) == [auth.oidc_tx_cookie(answer["state"])]
    assert browser.get("/api/auth/status").json()["authenticated"] is True


def test_a_callback_reads_only_the_transaction_of_its_own_state(browser, provider, admin):
    """The cookie of the `state` named must hold that `state`: another transaction of the same
    browser, put under that name, is refused and nothing is exchanged."""
    _signed_in(browser, provider, admin)
    browser.post("/api/auth/logout")
    first = provider.authorize(_start(browser).headers["location"], **ADA)
    second = provider.authorize(_start(browser).headers["location"], **ADA)
    exchanges = provider.fetched("/token")
    swapped = browser.cookies.get(auth.oidc_tx_cookie(first["state"]))
    name = auth.oidc_tx_cookie(second["state"])
    browser.cookies.set(name, swapped, domain="console.test", path="/api/auth")
    refused = browser.get("/api/auth/oidc/callback", params=second)
    assert _failure(refused) == "auth.oidc_state_mismatch"
    assert provider.fetched("/token") == exchanges
    # the first one, untouched, still finishes
    assert browser.get("/api/auth/oidc/callback", params=first).headers["location"] == "/"


def test_a_browser_keeps_a_bounded_number_of_sign_ins_in_flight(browser, provider, monkeypatch):
    """A page that makes a browser start sign-ins over and over cannot grow its cookies: past
    `OIDC_TX_MOST` the oldest are dropped, and their callbacks are refused. (A transaction's
    age is its cookie's issue time, in whole seconds: the starts here are a second apart.)"""
    real, starts = time.time, []
    for n in range(auth.OIDC_TX_MOST + 3):
        monkeypatch.setattr(time, "time", lambda n=n: real() + n)
        starts.append(_start(browser, f"/v2/agents?n={n}"))
    monkeypatch.setattr(time, "time", real)
    prefix = f"{auth.OIDC_TX_COOKIE}_"
    held = sorted(name for name in browser.cookies.keys() if name.startswith(prefix))
    assert held == sorted(_tx_cookie(start) for start in starts[-auth.OIDC_TX_MOST :])
    oldest = provider.authorize(starts[0].headers["location"], **ADA)
    refused = browser.get("/api/auth/oidc/callback", params=oldest)
    assert _failure(refused) == "auth.oidc_state_mismatch"


def _transactions_held(browser) -> int:
    """Bytes the browser's transaction cookies take of its Cookie header (`name=value; ` each)."""
    prefix = f"{auth.OIDC_TX_COOKIE}_"
    return sum(
        len(name) + 1 + len(value) + 2
        for name, value in browser.cookies.items()
        if name.startswith(prefix)
    )


@pytest.mark.parametrize("length", [1, 200, auth.OIDC_TX_NEXT_MOST, 700, 1024])
def test_the_transactions_in_flight_stay_within_the_cookie_budget(
    browser, provider, monkeypatch, length
):
    """However many sign-ins a page makes the browser start, and however long the page they
    return to, their cookies stay within `OIDC_TX_BYTES_MOST`: the line nginx refuses past
    8 KB (400 for every /api/auth/* request of the browser) is never reached by them."""
    real = time.time
    page = ("/v2/agents?q=" + "a" * 1024)[:length] if length > 1 else "/"
    for n in range(20):
        monkeypatch.setattr(time, "time", lambda n=n: real() + n)
        start = _start(browser, page)
        assert _tx_cookie(start) in browser.cookies  # the newest is always kept
        assert _transactions_held(browser) <= auth.OIDC_TX_BYTES_MOST
    monkeypatch.setattr(time, "time", real)


def test_a_page_too_long_for_a_transaction_is_not_carried(browser, provider, admin):
    _signed_in(browser, provider, admin)
    browser.post("/api/auth/logout")
    fits = "/v2/agents?q=" + "a" * (auth.OIDC_TX_NEXT_MOST - len("/v2/agents?q="))
    assert len(fits) == auth.OIDC_TX_NEXT_MOST
    assert _sso(browser, provider, fits, **ADA).headers["location"] == fits
    browser.post("/api/auth/logout")
    assert _sso(browser, provider, fits + "a", **ADA).headers["location"] == "/"


def test_the_budget_rests_on_nginx_s_default_header_line():
    """`OIDC_TX_BYTES_MOST` is half of nginx's default line of 8 KB: a site that set its own
    large_client_header_buffers would need the budget worked out again."""
    site_script = pathlib.Path(__file__).resolve().parents[2] / "infra" / "ec2" / "nginx-site.sh"
    site = site_script.read_text(encoding="utf-8")
    assert "large_client_header_buffers" not in site
    assert auth.OIDC_TX_BYTES_MOST == 8192 // 2


def test_a_tampered_or_foreign_transaction_cookie_is_refused(browser, provider):
    query = provider.authorize(_start(browser).headers["location"], **ADA)
    name = auth.oidc_tx_cookie(query["state"])
    genuine = browser.cookies.get(name)
    for forged in (genuine[:-4] + "AAAA", "not-a-cookie", genuine[10:]):
        browser.cookies.delete(name)
        browser.cookies.set(name, forged, domain="console.test", path="/api/auth")
        response = browser.get("/api/auth/oidc/callback", params=query)
        assert _failure(response) == "auth.oidc_state_mismatch"
    assert not provider.fetched("/token")


def test_a_transaction_expires_after_ten_minutes(browser, provider, monkeypatch):
    query = provider.authorize(_start(browser).headers["location"], **ADA)
    name = auth.oidc_tx_cookie(query["state"])
    genuine = browser.cookies.get(name)
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 601)
    browser.cookies.set(name, genuine, domain="console.test", path="/api/auth")
    assert _failure(browser.get("/api/auth/oidc/callback", params=query)) == (
        "auth.oidc_state_mismatch"
    )


def test_the_providers_own_refusal_is_reported_as_such(browser, provider):
    start = _start(browser)
    state = _state(start)
    response = browser.get(
        "/api/auth/oidc/callback", params={"error": "access_denied", "state": state}
    )
    assert _failure(response) == "auth.oidc_denied"
    assert '=""' in _set_cookies(response)[auth.oidc_tx_cookie(state)]


# ─── the provider leg failing ──────────────────────────────────────────────────


def test_a_provider_that_is_down_is_told_on_the_consoles_own_page(browser, provider):
    provider.down = True
    response = browser.get("/api/auth/oidc/login")
    assert _failure(response) == "auth.oidc_unavailable"
    assert not {name for name, line in _transactions_set(response).items() if '=""' not in line}


def test_a_provider_outage_is_noticed_even_with_a_cached_discovery_document(
    browser, provider, monkeypatch
):
    _start(browser)  # caches the document
    provider.down = True
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 6)  # past the freshness window
    assert _failure(browser.get("/api/auth/oidc/login")) == "auth.oidc_unavailable"


def test_anonymous_sign_in_starts_do_not_each_cost_a_call_to_the_provider(browser, provider):
    """The start of a sign-in needs no session; twenty-five of them in a burst must not be
    twenty-five outbound requests."""
    for _ in range(25):
        _start(browser)
    assert provider.fetched("/openid-configuration") == 1


def test_a_provider_that_is_down_is_asked_once_not_once_per_request(browser, provider):
    provider.down = True
    for _ in range(25):
        assert _failure(browser.get("/api/auth/oidc/login")) == "auth.oidc_unavailable"
    assert provider.fetched("/openid-configuration") == 1


def test_a_wrong_client_secret_fails_the_exchange(browser, provider):
    provider.client_secret = "another-secret"
    assert _failure(_sso(browser, provider, **ADA)) == "auth.oidc_exchange_failed"
    assert _user("sub-ada") is None


def test_a_discovery_document_for_another_issuer_is_a_misconfiguration(browser, provider):
    provider.discovery_overrides = {"issuer": f"{ISSUER}-other"}
    assert _failure(browser.get("/api/auth/oidc/login")) == "auth.oidc_misconfigured"


@pytest.mark.parametrize(
    "claims",
    [
        {"iss": f"{ISSUER}/"},  # compared character for character
        {"iss": "https://evil.example/realms/test"},
        {"aud": "coa-web"},  # a token for the other product's client
        {"aud": [CLIENT_ID, "coa-web"], "azp": "coa-web"},
        {"azp": "coa-web"},
        {"exp": int(time.time()) - 3600},
        {"nonce": "someone-elses-sign-in"},
        # the password was last entered longer ago than a console session may last
        {"auth_time": int(time.time()) - 8 * 3600 - 120},
        {"auth_time": "yesterday"},
        {"auth_time": True},
        {"sub": ""},
        {"sub": 12345},
    ],
)
def test_an_id_token_that_is_not_ours_is_refused(browser, provider, claims):
    assert _failure(_sso(browser, provider, **{**ADA, **claims})) == "auth.oidc_invalid_token"
    assert _user("sub-ada") is None
    assert browser.get("/api/auth/status").json()["authenticated"] is False


def test_a_password_entered_within_the_session_lifetime_is_recent_enough(
    browser, provider, admin
):
    _signed_in(browser, provider, admin)
    recent = {**ADA, "auth_time": int(time.time()) - 8 * 3600 + 120}
    assert _sso(browser, provider, **recent).headers["location"] == "/"


@pytest.mark.parametrize("missing", ["exp", "iat", "sub", "aud", "nonce", "auth_time"])
def test_an_id_token_missing_a_required_claim_is_refused(browser, provider, monkeypatch, missing):
    original = provider.id_token
    monkeypatch.setattr(
        provider, "id_token", lambda **claims: original(drop=(missing,), **claims)
    )
    assert _failure(_sso(browser, provider, **ADA)) == "auth.oidc_invalid_token"
    assert _user("sub-ada") is None


def test_an_id_token_signed_by_someone_else_is_refused(browser, provider, monkeypatch):
    stranger = oidc_fakes.FakeProvider(key=oidc_fakes._rsa_key("stranger"))  # same kid
    monkeypatch.setattr(provider, "id_token", stranger.id_token)
    assert _failure(_sso(browser, provider, **ADA)) == "auth.oidc_invalid_token"
    assert _user("sub-ada") is None


def test_an_unsigned_or_symmetric_token_is_refused(browser, provider, monkeypatch):
    import jwt as pyjwt

    now = int(time.time())

    def claims_of(nonce, **claims):
        return {"iss": ISSUER, "aud": CLIENT_ID, "exp": now + 300, "iat": now,
                "nonce": nonce, **claims}

    def none_token(*, nonce, **claims):
        return oidc_fakes.unsigned(claims_of(nonce, **claims))

    def hs256_token(*, nonce, **claims):
        # "signed" with a secret anyone can know: the published key id
        return pyjwt.encode(claims_of(nonce, **claims), "key-1", algorithm="HS256",
                            headers={"kid": provider.kid})

    for forge in (none_token, hs256_token):
        monkeypatch.setattr(provider, "id_token", forge)
        assert _failure(_sso(browser, provider, **ADA)) == "auth.oidc_invalid_token"
    assert _user("sub-ada") is None


def test_a_rotated_signing_key_is_picked_up_from_the_jwks(browser, provider, admin, monkeypatch):
    _signed_in(browser, provider, admin)  # JWKS cached with key-1
    provider.key, provider.kid = oidc_fakes._rsa_key("rotated"), "key-2"
    # the cached JWKS is refetched for an unknown kid, but not more often than every 30 s
    assert _failure(_sso(browser, provider, **ADA)) == "auth.oidc_invalid_token"
    monkeypatch.setattr(oidc, "_JWKS_MIN_REFRESH_S", 0)  # ... which have now passed
    assert _sso(browser, provider, **ADA).headers["location"] == "/"


# ─── role, validity and status stay the console's ──────────────────────────────


def test_disabled_and_expired_accounts_are_refused_at_sign_in_with_their_reason(
    browser, provider, admin
):
    row = _signed_in(browser, provider, admin)
    assert admin.patch(f"/api/users/{row.id}", json={"status": "disabled"}).status_code == 200
    assert _failure(_sso(browser, provider, **ADA)) == "auth.account_disabled"
    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    assert admin.patch(
        f"/api/users/{row.id}", json={"status": "active", "expires_at": past}
    ).status_code == 200
    assert _failure(_sso(browser, provider, **ADA)) == "auth.account_expired"
    assert browser.get("/api/auth/status").json()["authenticated"] is False


def test_a_role_change_reaches_a_live_session_on_the_next_request(browser, provider, admin):
    row = _signed_in(browser, provider, admin)
    assert browser.get("/api/users").status_code == 403
    assert admin.patch(f"/api/users/{row.id}", json={"role": "admin"}).status_code == 200
    assert browser.get("/api/users").status_code == 200
    assert browser.get("/api/auth/status").json()["role"] == "admin"


def test_expiring_an_account_ends_its_live_session_at_once(browser, provider, admin):
    row = _signed_in(browser, provider, admin)
    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    assert admin.patch(f"/api/users/{row.id}", json={"expires_at": past}).status_code == 200
    assert browser.get("/api/agents").status_code == 401


def test_a_disabled_accounts_old_session_stays_dead_after_it_is_enabled_again(
    browser, provider, admin
):
    row = _signed_in(browser, provider, admin)
    assert admin.patch(f"/api/users/{row.id}", json={"status": "disabled"}).status_code == 200
    assert browser.get("/api/agents").status_code == 401
    assert admin.patch(f"/api/users/{row.id}", json={"status": "active"}).status_code == 200
    assert browser.get("/api/agents").status_code == 401  # the old cookie does not come back
    assert _sso(browser, provider, **ADA).headers["location"] == "/"
    assert browser.get("/api/agents").status_code == 200


def test_the_providers_admin_group_means_nothing_here(browser, provider, admin):
    claims = {**ADA, "groups": ["Admin"], "realm_access": {"roles": ["admin"]}}
    row = _signed_in(browser, provider, admin, claims)
    assert row.role == "member"
    assert browser.get("/api/users").status_code == 403


# ─── the built-in administrator ────────────────────────────────────────────────


def test_the_builtin_administrator_signs_in_locally_while_the_provider_is_down(app, provider):
    provider.down = True
    with _client(app) as client:
        response = client.post("/api/auth/login", json=ADMIN)
        assert response.status_code == 200, response.text
        assert response.json()["role"] == "admin" and response.json()["user_id"] is None
        assert "Path=/api;" in _set_cookies(response)[auth.COOKIE_NAME] + ";"
        assert client.get("/api/users").status_code == 200
        # its sign-out stays on the console: it has no session at the provider
        assert client.post("/api/auth/logout").json() == {"ok": True, "logout_url": None}
    assert not provider.calls


def test_a_live_session_does_not_need_the_provider(browser, provider, admin):
    _signed_in(browser, provider, admin)
    provider.down = True
    oidc.reset_cache()
    assert browser.get("/api/agents").status_code == 200
    assert browser.get("/api/auth/status").json()["authenticated"] is True


def test_the_local_form_knows_no_account_but_the_builtin_administrator(browser, provider, admin):
    _signed_in(browser, provider, admin)
    with _client(browser.app) as client:
        for username in ("ada", "ada@acme.example", "nobody"):
            response = client.post(
                "/api/auth/login", json={"username": username, "password": ADMIN["password"]}
            )
            assert response.status_code == 401
            assert response.json()["code"] == "auth.invalid_credentials"
        assert client.post(
            "/api/auth/register",
            json={"username": "eve", "email": "eve@acme.example", "password": "sufficient-pass"},
        ).status_code in (401, 404, 405)
    assert _user("sub-ada").login_count == 1


# ─── signing out ───────────────────────────────────────────────────────────────


def test_sign_out_clears_the_session_and_names_the_providers_logout(browser, provider, admin):
    row = _signed_in(browser, provider, admin)
    db = SessionLocal()
    try:
        kept = db.query(OidcSession).filter(OidcSession.user_id == row.id).one()
        assert kept.idp_session_id == "sid-a" and len(kept.handle_hash) == 64
        id_token = kept.id_token
    finally:
        db.close()

    response = browser.post("/api/auth/logout")
    assert response.status_code == 200
    target = urllib.parse.urlsplit(response.json()["logout_url"])
    assert f"{target.scheme}://{target.netloc}{target.path}" == (
        f"{ISSUER}/protocol/openid-connect/logout"
    )
    assert dict(urllib.parse.parse_qsl(target.query)) == {
        "client_id": CLIENT_ID,
        "post_logout_redirect_uri": f"{CONSOLE}/",
        "id_token_hint": id_token,  # with it the provider does not ask for confirmation
    }
    cookies = _set_cookies(response)
    assert 'launchpad_session=""' in cookies[auth.COOKIE_NAME]
    assert "Path=/api;" in cookies[auth.COOKIE_NAME] + ";"
    assert 'launchpad_oidc_session=""' in cookies[auth.OIDC_SESSION_COOKIE]
    assert browser.get("/api/agents").status_code == 401

    db = SessionLocal()
    try:
        assert db.query(OidcSession).count() == 0  # the kept token is gone with the session
    finally:
        db.close()
    # sign-out is a session's own act: without one there is nothing to sign out of
    assert browser.post("/api/auth/logout").status_code == 401


def test_a_signed_out_cookie_value_is_dead_not_merely_forgotten(browser, provider, admin):
    """Clearing the cookie asks the browser to forget it. A copy of the value (another
    tab's memory, a proxy log, a shared machine) must stop working at sign-out too."""
    _signed_in(browser, provider, admin)
    with _client(browser.app) as second_device:
        assert _sso(second_device, provider, **ADA).headers["location"] == "/"
        copy = browser.cookies.get(auth.COOKIE_NAME)
        assert browser.post("/api/auth/logout").status_code == 200
        with _client(browser.app) as thief:
            thief.cookies.set(auth.COOKIE_NAME, copy, domain="console.test", path="/api")
            assert thief.get("/api/agents").status_code == 401
            assert thief.get("/api/auth/status").json()["authenticated"] is False
        # the account's other sessions end with it: a stateless cookie has no finer grain
        assert second_device.get("/api/agents").status_code == 401
    assert admin.get("/api/users").status_code == 200  # nobody else is signed out
    assert _sso(browser, provider, **ADA).headers["location"] == "/"
    assert browser.get("/api/agents").status_code == 200


def test_the_builtin_administrators_signed_out_cookie_is_dead_too(app, provider):
    with _client(app) as client, _client(app) as thief, _client(app) as other_admin:
        assert client.post("/api/auth/login", json=ADMIN).status_code == 200
        assert other_admin.post("/api/auth/login", json=ADMIN).status_code == 200
        copy = client.cookies.get(auth.COOKIE_NAME)
        assert client.post("/api/auth/logout").status_code == 200
        thief.cookies.set(auth.COOKIE_NAME, copy, domain="console.test", path="/api")
        assert thief.get("/api/users").status_code == 401
        assert other_admin.get("/api/users").status_code == 401  # every admin session
        # the counter is on disk: a restart (cache gone) does not bring the cookie back
        auth.reset_admin_generation_cache()
        assert thief.get("/api/users").status_code == 401
        assert client.post("/api/auth/login", json=ADMIN).status_code == 200
        assert client.get("/api/users").status_code == 200


def test_a_console_with_a_provider_marks_every_cookie_secure_whatever_the_run_mode(
    browser, provider, admin
):
    """The run mode of these tests is `dev`; the sign-in transaction and the session must
    still never travel in the clear."""
    start = _start(browser)
    assert "Secure" in _set_cookies(start)[_tx_cookie(start)]
    _signed_in(browser, provider, admin)
    browser.post("/api/auth/logout")
    cookies = _set_cookies(_sso(browser, provider, **ADA))
    for name in (auth.COOKIE_NAME, auth.OIDC_SESSION_COOKIE):
        assert "Secure" in cookies[name], name


def test_sign_out_still_works_when_the_provider_cannot_be_asked(browser, provider, admin):
    _signed_in(browser, provider, admin)
    provider.down = True
    oidc.reset_cache()  # nothing cached to fall back on
    assert browser.post("/api/auth/logout").json() == {"ok": True, "logout_url": None}
    assert browser.get("/api/agents").status_code == 401


def test_a_stolen_handle_is_useless_without_the_row(browser, provider, admin):
    _signed_in(browser, provider, admin)
    handle = browser.cookies.get(auth.OIDC_SESSION_COOKIE)
    assert browser.post("/api/auth/logout").json()["logout_url"]
    # the row went with the sign-out; replaying the handle under another session
    # (here the built-in administrator's) yields no ID token
    assert browser.post("/api/auth/login", json=ADMIN).status_code == 200
    browser.cookies.set(auth.OIDC_SESSION_COOKIE, handle, domain="console.test", path="/api/auth")
    assert browser.post("/api/auth/logout").json() == {"ok": True, "logout_url": None}


def test_deleting_an_account_removes_its_kept_tokens_and_its_session(browser, provider, admin):
    row = _signed_in(browser, provider, admin)
    assert admin.delete(f"/api/users/{row.id}").status_code == 200
    assert browser.get("/api/agents").status_code == 401
    db = SessionLocal()
    try:
        assert db.query(OidcSession).count() == 0
    finally:
        db.close()
    # the identity may come back, as a new pending account with a new id
    assert _failure(_sso(browser, provider, **ADA)) == "auth.account_pending"
    assert _user("sub-ada").id != row.id


def test_lapsed_kept_tokens_are_swept_on_the_next_sign_in(browser, provider, admin):
    row = _signed_in(browser, provider, admin)
    db = SessionLocal()
    try:
        db.query(OidcSession).update({"expires_at": datetime.now(UTC) - timedelta(seconds=1)})
        db.commit()
    finally:
        db.close()
    with _client(browser.app) as other:
        assert _sso(other, provider, **ADA).headers["location"] == "/"
    db = SessionLocal()
    try:
        assert db.query(OidcSession).filter(OidcSession.user_id == row.id).count() == 1
    finally:
        db.close()
    # the lapsed handle answers no token
    assert browser.post("/api/auth/logout").json()["logout_url"] is None


# ─── the provider ending a session (back-channel logout) ───────────────────────


def _backchannel(app, token: str):
    with _client(app) as idp:  # the provider's own call: no console session
        return idp.post("/api/auth/oidc/backchannel-logout", data={"logout_token": token})


def test_the_provider_ending_a_session_ends_the_console_sessions_of_that_account(
    browser, provider, admin
):
    _signed_in(browser, provider, admin)
    with _client(browser.app) as second_device, _client(browser.app) as bob:
        assert _sso(second_device, provider, **{**ADA, "sid": "sid-a2"}).headers["location"] == "/"
        _signed_in(bob, provider, admin, BOB)

        response = _backchannel(browser.app, provider.logout_token(sub="sub-ada", sid="sid-a"))
        assert response.status_code == 200 and response.json() == {"ok": True}
        assert response.headers["cache-control"] == "no-store"

        assert browser.get("/api/agents").status_code == 401
        assert second_device.get("/api/agents").status_code == 401  # every session of the account
        assert bob.get("/api/agents").status_code == 200  # nobody else's
        assert admin.get("/api/users").status_code == 200

    db = SessionLocal()
    try:
        assert {row.idp_session_id for row in db.query(OidcSession)} == {"sid-b"}
    finally:
        db.close()
    # the account itself is untouched: the next sign-in works
    assert _sso(browser, provider, **ADA).headers["location"] == "/"
    assert browser.get("/api/agents").status_code == 200


class _Directory:
    """The provider's directory as `services/idp_directory.py` asks it: who is disabled."""

    def __init__(self, disabled: set[str]) -> None:
        self.disabled = disabled
        self.asked: list[str] = []

    def invoke(self, **kwargs):
        email = json.loads(kwargs["Payload"])["email"]
        self.asked.append(email)
        answer = {"email": email, "exists": True, "enabled": email not in self.disabled}
        return {"Payload": io.BytesIO(json.dumps(answer).encode())}


def _mint(username: str) -> str:
    """A `/v1` access credential of that account (the row: the pairing walk through the
    provider is `tests/api_access`)."""
    return accounts.api_credential(username)


def _v1(app, credential: str) -> int:
    with _client(app) as caller:
        return caller.get("/v1/agents", headers=accounts.bearer(credential)).status_code


def test_disabling_a_person_at_the_provider_stops_their_account_and_credentials_in_one_action(
    browser, provider, admin, monkeypatch
):
    """The operator's one action is `disable-user` at the provider: it disables the person
    and ends their sessions, which is what notifies the console. The console then asks the
    directory and — the person being disabled there — disables the account. Their `/v1`
    access credentials end with the notification itself (it ends the account's sessions)."""
    monkeypatch.setenv("LAUNCHPAD_OIDC_DIRECTORY_FUNCTION", "acme-dev-idp-init")
    get_settings.cache_clear()
    directory = _Directory(disabled={ADA["email"]})
    monkeypatch.setattr(identity_provider, "_lambda_client", lambda: directory)
    _signed_in(browser, provider, admin)
    with _client(browser.app) as bob:
        _signed_in(bob, provider, admin, BOB)
        ada_key, bob_key = _mint("ada"), _mint("bob")
        assert _v1(browser.app, ada_key) == 200 and _v1(browser.app, bob_key) == 200

        # an ordinary sign-out of someone who is NOT disabled ends their sessions — the
        # credentials with them — and nothing else: the account stays, they sign in again
        assert _backchannel(browser.app, provider.logout_token(sub="sub-bob")).status_code == 200
        idp_directory.drain()
        assert directory.asked == [BOB["email"]]
        assert _v1(browser.app, bob_key) == 401
        assert _sso(bob, provider, **BOB).headers["location"] == "/"
        bob_key = _mint("bob")

        assert _backchannel(browser.app, provider.logout_token(sub="sub-ada")).status_code == 200
        idp_directory.drain()
        assert directory.asked == [BOB["email"], ADA["email"]]
        assert _v1(browser.app, ada_key) == 401
        assert _v1(browser.app, bob_key) == 200
        assert bob.get("/api/agents").status_code == 200
    ada = next(u for u in admin.get("/api/users").json()["items"] if u["email"] == ADA["email"])
    assert ada["status"] == "disabled"
    # the account does not come back by signing in again
    assert _failure(_sso(browser, provider, **ADA)) == "auth.account_disabled"


def test_without_a_directory_a_logout_notification_ends_sessions_and_disables_nobody(
    browser, provider, admin, monkeypatch
):
    def explode():
        raise AssertionError("the directory was asked although none is configured")

    monkeypatch.setattr(identity_provider, "_lambda_client", explode)
    _signed_in(browser, provider, admin)
    credential = _mint("ada")
    assert _backchannel(browser.app, provider.logout_token(sub="sub-ada")).status_code == 200
    idp_directory.drain()
    assert _v1(browser.app, credential) == 401          # ended with the sessions …
    assert _sso(browser, provider, **ADA).headers["location"] == "/"   # … the account is not
    assert _v1(browser.app, _mint("ada")) == 200


def test_a_logout_token_that_names_only_the_session_is_enough(browser, provider, admin):
    _signed_in(browser, provider, admin)
    token = provider.logout_token(drop=("sub",), sid="sid-a")
    assert _backchannel(browser.app, token).status_code == 200
    assert browser.get("/api/agents").status_code == 401


def test_a_logout_for_an_identity_without_an_account_is_accepted_and_changes_nothing(
    browser, provider, admin
):
    _signed_in(browser, provider, admin)
    token = provider.logout_token(sub="sub-nobody", sid="sid-nobody")
    assert _backchannel(browser.app, token).status_code == 200
    assert browser.get("/api/agents").status_code == 200


@pytest.mark.parametrize(
    "forge",
    [
        lambda p: p.id_token(nonce="n"),  # an ID token is not a logout token
        lambda p: p.logout_token(nonce="n"),
        lambda p: p.logout_token(events={}),
        lambda p: p.logout_token(drop=("events",)),
        lambda p: p.logout_token(drop=("sub", "sid")),
        lambda p: p.logout_token(drop=("jti",)),
        lambda p: p.logout_token(drop=("iat",)),
        lambda p: p.logout_token(aud="coa-web"),
        lambda p: p.logout_token(iss="https://evil.example/realms/test"),
        lambda p: p.logout_token(iat=int(time.time()) - 3600, drop=("exp",)),  # an old capture
        lambda p: p.logout_token(exp=int(time.time()) - 3600),
        lambda p: oidc_fakes.FakeProvider(key=oidc_fakes._rsa_key("stranger")).logout_token(),
        lambda p: oidc_fakes.unsigned({"iss": ISSUER, "aud": CLIENT_ID, "sub": "sub-ada",
                                       "iat": int(time.time()), "jti": "j",
                                       "events": {oidc.BACKCHANNEL_LOGOUT_EVENT: {}}}),
        lambda p: "not-a-token",
    ],
)
def test_a_logout_token_that_does_not_check_out_ends_nothing(browser, provider, admin, forge):
    _signed_in(browser, provider, admin)
    response = _backchannel(browser.app, forge(provider))
    assert response.status_code == 400
    assert response.json()["code"] == "auth.oidc_invalid_token"
    assert browser.get("/api/agents").status_code == 200


def test_the_backchannel_route_needs_its_form_field(browser):
    assert _backchannel(browser.app, "").status_code in (400, 422)
    with _client(browser.app) as idp:
        assert idp.post("/api/auth/oidc/backchannel-logout").status_code == 422
        assert idp.post(
            "/api/auth/oidc/backchannel-logout", json={"logout_token": "x"}
        ).status_code == 422


def test_forged_logout_tokens_do_not_buy_a_jwks_fetch_each(browser, provider, admin):
    _signed_in(browser, provider, admin)
    before = provider.fetched("/certs")
    stranger = oidc_fakes.FakeProvider(key=oidc_fakes._rsa_key("stranger"), kid="unknown-kid")
    for _ in range(5):
        assert _backchannel(browser.app, stranger.logout_token()).status_code == 400
    assert provider.fetched("/certs") - before <= 1
